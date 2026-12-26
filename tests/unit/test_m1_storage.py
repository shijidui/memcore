"""M1 Storage, Dual-DB, Sentinel Cache, Crash Protocol, Cursor Mapping & Write Lock Tests (H1 & H3)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from unittest import mock

from test_layout import PACKAGE_PARENT

from memcore.config import VaultPaths
from memcore.retrieval.client import health_via_daemon
from memcore.retrieval.recall_core import recall_detailed, run_session_hook_recall
from memcore.storage.crash_protocol import (
    FourStepCommitter,
    read_ssot_rev,
    reconcile_crash_state,
)
from memcore.storage.index_db import (
    migrate_legacy_single_db,
    read_index_rev,
    sync_index_db,
    write_index_rev,
)
from memcore.storage.locks import (
    FileDriftError,
    FileSnapshotGuard,
    VaultLockTimeoutError,
    VaultWriteLock,
)
from memcore.storage.runtime_db import open_runtime_db, restore_cursors_from_snapshot


def _wal_size(db_path: Path) -> int:
    wal = Path(str(db_path) + "-wal")
    return wal.stat().st_size if wal.is_file() else 0


class M1StorageTests(unittest.TestCase):
    def test_bitemporal_storage_objective_fts_and_zero_byte_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            obs = paths.observations_dir / "2026-12-18.md"
            obs.write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n"
                "1. **活跃矩阵决策。** 决定把矩阵库重构推迟到寒假。 → 极度克制主观推断标记词XYZ｜推断 "
                "<!-- mem:id=20261218-a1b2c3 type=project_decision src=agy:55e2d15f@L1-L5 ent=ent_matrix -->\n"
                "2. **历史膝盖旧伤。** 跑步膝盖疼暂停训练。 "
                "<!-- mem:id=20261018-9f8e7d type=fact status=superseded by=20261103-c4d5e6 at=2026-11-03 -->\n\n"
                "## 观察中（未到门槛）\n"
                "- 早期过期观察记录 <!-- expired: 30天未复现 -->\n",
                encoding="utf-8",
            )
            res = sync_index_db(paths, use_daemon=False)
            self.assertEqual((res["active_chunks"], res["inactive_chunks"], res["total_chunks"]), (1, 2, 3))
            self.assertEqual(paths.index_rev_file.stat().st_size, 8)
            self.assertEqual(read_index_rev(paths.index_rev_file), res["index_rev"])
            self.assertEqual(_wal_size(paths.index_db), 0)

            conn = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT count(*) FROM chunks").fetchone()[0], 3)
                self.assertEqual(conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0], 1)
                self.assertEqual(
                    conn.execute("SELECT mem_id, entity_id FROM memory_links").fetchall(),
                    [("20261218-a1b2c3", "ent_matrix")],
                )
                row = conn.execute(
                    "SELECT title, fact, inference FROM chunks WHERE mem_id = '20261218-a1b2c3'"
                ).fetchone()
                self.assertEqual(row[0], "活跃矩阵决策。")
                self.assertEqual(row[1], "决定把矩阵库重构推迟到寒假。")
                self.assertIn("主观推断标记词XYZ", row[2])
                fts_toks = conn.execute("SELECT tokens FROM chunks_fts WHERE mem_id = '20261218-a1b2c3'").fetchone()[0]
                self.assertNotIn("xyz", fts_toks.lower(), "Inference tokens must be excluded from FTS5")
                sup = conn.execute(
                    "SELECT status, superseded_by, valid_until FROM chunks WHERE mem_id = '20261018-9f8e7d'"
                ).fetchone()
                self.assertEqual(sup, ("superseded", "20261103-c4d5e6", "2026-11-03"))
            finally:
                conn.close()

            # Recall by objective words preserves inference in rendered text; superseded never leaks
            hits, _ = recall_detailed("我之前决定矩阵库重构推迟寒假", use_daemon=False, profile_dir=paths.root)
            self.assertEqual(len(hits), 1)
            self.assertIn("**活跃矩阵决策。**", hits[0].text)
            self.assertIn("→ 极度克制主观推断标记词XYZ｜推断", hits[0].text)
            sup_hits, _ = recall_detailed("跑步膝盖疼暂停训练", use_daemon=False, profile_dir=paths.root)
            self.assertEqual(sup_hits, [])

    def test_migrate_legacy_single_db_lossless_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.index_dir.mkdir(parents=True, exist_ok=True)
            lconn = sqlite3.connect(str(paths.legacy_db))
            lconn.executescript(
                """
                CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, doc_path TEXT, doc_date TEXT, section TEXT, text TEXT, content_hash TEXT, dim INTEGER, vec BLOB, updated_at TEXT, source_keys TEXT);
                CREATE TABLE cursors (source_key TEXT PRIMARY KEY, source_type TEXT, path TEXT, last_mtime REAL, last_size INTEGER, last_line INTEGER, updated_at TEXT);
                CREATE TABLE hook_dedup (conversation_id TEXT PRIMARY KEY, last_input_hash TEXT, updated_at REAL, topic_anchor TEXT, injected_ids TEXT);
                CREATE TABLE recall_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mode TEXT, skip_reason TEXT, elapsed_ms REAL, hit_count INTEGER, hit_ids TEXT, top_fused REAL);
                CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_at TEXT, agy_files INTEGER, dsh_files INTEGER, claude_files INTEGER, gemini_files INTEGER, codex_files INTEGER, turns_extracted INTEGER, status TEXT, summary TEXT);
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO chunks VALUES ('c1', 'observations/2026-12-10.md', '2026-12-10', '样本', '**标题。** 客观内容 → 推断文本｜推断', 'h1', 4, zeroblob(16), '2026-12-10 10:00:00', 'agy:1111');
                INSERT INTO chunks VALUES ('c2', 'observations/2026-10-10.md', '2026-10-10', '样本', '旧伤记录 <!-- superseded: 2026-11-03 已恢复 -->', 'h2', 4, zeroblob(16), '2026-10-10 10:00:00', '');
                INSERT INTO cursors VALUES ('agy:abc', 'agy', '/tmp/a', 1.0, 10, 5, '2026-12-18 10:00:00');
                INSERT INTO cursors VALUES ('codex:xyz', 'codex', '/tmp/c', 2.0, 20, 8, '2026-12-18 10:00:00');
                INSERT INTO hook_dedup VALUES ('agy:s1', 'hash1', 1700000000.0, '矩阵库', 'c1');
                INSERT INTO recall_logs(ts, mode, skip_reason, elapsed_ms, hit_count, hit_ids, top_fused) VALUES ('2026-12-18 11:00:00', 'hybrid', '', 42.5, 1, 'c1', 0.81);
                INSERT INTO runs(run_at, agy_files, dsh_files, claude_files, gemini_files, codex_files, turns_extracted, status, summary) VALUES ('2026-12-18 23:30:00', 1, 0, 1, 0, 1, 12, 'ok', 'done');
                INSERT INTO meta VALUES ('last_nightly_alert', '');
                """
            )
            lconn.commit()
            lconn.close()

            s1 = migrate_legacy_single_db(paths.root)
            s2 = migrate_legacy_single_db(paths.root)
            self.assertEqual((s1["chunks"], s1["chunks_fts"], s1["cursors"]), (2, 1, 2))
            self.assertEqual((s2["recall_logs"], s2["runs"]), (1, 1))
            self.assertEqual(_wal_size(paths.index_db), 0)

            rt = open_runtime_db(paths.runtime_db)
            try:
                self.assertEqual(rt.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(rt.execute("SELECT source_type FROM cursors WHERE source_key = 'agy:abc'").fetchone()[0], "antigravity")
            finally:
                rt.close()

    def test_four_step_crash_injection_and_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            obs_file = paths.observations_dir / "2026-12-19.md"
            md_v1 = "# 观察日志 · 2026-12-19\n\n## 今日样本\n\n1. **崩溃恢复测试样本。** 验证四步协议断电自愈能力。\n"

            with self.assertRaisesRegex(RuntimeError, "after Step 1"):
                FourStepCommitter(
                    paths, use_daemon=False,
                    fault_injector=lambda st: (_ for _ in ()).throw(RuntimeError("after Step 1")) if st == "after_step1" else None,
                ).commit(
                    ssot_writes={obs_file: md_v1},
                    cursor_updates=[{"source_key": "agy:crash1", "last_mtime": 1.0, "last_size": 100, "last_line": 10}],
                )
            self.assertEqual(read_ssot_rev(paths), 1)
            rec = reconcile_crash_state(paths, use_daemon=False)
            self.assertTrue(rec["reconciled"])
            self.assertEqual(rec["sync"]["active_chunks"], 1)
            self.assertFalse(reconcile_crash_state(paths, use_daemon=False)["reconciled"])

            md_v2 = md_v1 + "2. **第二步崩溃样本。** 验证 Step 2 后中断重试幂等。\n"
            with self.assertRaisesRegex(RuntimeError, "after Step 2"):
                FourStepCommitter(
                    paths, use_daemon=False,
                    fault_injector=lambda st: (_ for _ in ()).throw(RuntimeError("after Step 2")) if st == "after_step2" else None,
                ).commit(
                    ssot_writes={obs_file: md_v2},
                    cursor_updates=[{"source_key": "agy:crash2", "last_mtime": 2.0, "last_size": 200, "last_line": 20}],
                )

            with self.assertRaisesRegex(RuntimeError, "after Step 3"):
                FourStepCommitter(
                    paths, use_daemon=False,
                    fault_injector=lambda st: (_ for _ in ()).throw(RuntimeError("after Step 3")) if st == "after_step3" else None,
                ).commit(
                    cursor_updates=[{"source_key": "agy:crash2", "last_mtime": 2.0, "last_size": 200, "last_line": 20}],
                    run_record={"turns_extracted": 5, "status": "ok", "summary": "step3"},
                )
            self.assertFalse(paths.cursors_snapshot.is_file())

            clean_res = FourStepCommitter(paths, use_daemon=False).commit(
                cursor_updates=[{"source_key": "agy:crash2", "last_mtime": 2.0, "last_size": 200, "last_line": 20}],
            )
            self.assertEqual(clean_res["sync"]["active_chunks"], 2)
            self.assertTrue(paths.cursors_snapshot.is_file())
            self.assertEqual(_wal_size(paths.index_db), 0)

    def test_cursors_snapshot_restore_maps_all_agy_to_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            snap_path = paths.cursors_snapshot
            entries = {f"agy:id-{i:03d}": [1700000000.0 + i, 100 + i, 10 + i] for i in range(96)}
            entries["claude:c1"] = [1700000100.0, 200, 20]
            snap_path.write_text(json.dumps({"schema_version": 2, "cursors": entries}), encoding="utf-8")
            conn = open_runtime_db(paths.runtime_db)
            try:
                self.assertGreaterEqual(restore_cursors_from_snapshot(conn, snap_path), 96)
                agy_rows = conn.execute(
                    "SELECT source_type, count(*) FROM cursors WHERE source_key LIKE 'agy:%' GROUP BY source_type"
                ).fetchall()
                self.assertEqual(len(agy_rows), 1)
                self.assertEqual(agy_rows[0][0], "antigravity")
                self.assertGreaterEqual(agy_rows[0][1], 96)
            finally:
                conn.close()

    def test_vault_write_lock_mutex_and_snapshot_drift_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            lock_a = VaultWriteLock(paths.write_lock_file, timeout=0.5)
            lock_b = VaultWriteLock(paths.write_lock_file, timeout=0.12, poll_interval=0.01)
            with lock_a:
                with self.assertRaises(VaultLockTimeoutError):
                    lock_b.acquire()
            with lock_b:
                pass

            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            obs = paths.observations_dir / "2026-12-19.md"
            obs.write_text("# 观察日志 · 2026-12-19\n\n## 今日样本\n\n1. 初始内容\n", encoding="utf-8")
            guard = FileSnapshotGuard([obs])
            obs.write_text("# 观察日志 · 2026-12-19\n\n## 今日样本\n\n1. 初始内容 <!-- retracted: user -->\n", encoding="utf-8")
            with self.assertRaises(FileDriftError):
                FourStepCommitter(paths, use_daemon=False).commit(ssot_writes={obs: "# overwritten"}, snapshot_guard=guard)
            self.assertIn("retracted", obs.read_text(encoding="utf-8"))

    def test_index_sync_detects_bitemporal_change_short_vec_and_wal_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            obs = paths.observations_dir / "2026-12-19.md"
            obs.write_text(
                "# 观察日志 · 2026-12-19\n\n## 今日样本\n\n"
                "1. **条目一。** 测试双时态字段同步。 <!-- mem:id=20261219-111111 type=fact status=superseded by=20261219-222222 at=2026-12-19 -->\n"
                "2. **条目二。** 测试短向量返回安全回退。 <!-- mem:id=20261219-222222 type=fact -->\n"
                "3. **条目三。** 第二条活跃记忆。 <!-- mem:id=20261219-333333 type=fact -->\n",
                encoding="utf-8",
            )
            # Short vector response (1 vector for 2 active chunks) must safely fall back without KeyError
            from memcore.config import MODEL_TAG
            def short_payload(req, *args, **kwargs):
                return dict(ok=True, model=MODEL_TAG, model_tag=MODEL_TAG, model_fingerprint="fp",
                            dim=2, vectors=[[0.1, 0.2]])
            with mock.patch("memcore.retrieval.client.daemon_rpc", side_effect=short_payload):
                res1 = sync_index_db(paths, use_daemon=True)
            self.assertEqual(res1["embedded"], 0)
            self.assertIn("wal_busy", res1)
            self.assertFalse(res1["wal_busy"])

            # Mutate only bi-temporal `at=` date (content_hash/status unchanged) -> must trigger incremental update
            obs.write_text(
                obs.read_text(encoding="utf-8").replace("at=2026-12-19", "at=2026-12-20"),
                encoding="utf-8",
            )
            res2 = sync_index_db(paths, use_daemon=False)
            self.assertTrue(res2["mutated"])
            conn = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                vu = conn.execute("SELECT valid_until FROM chunks WHERE mem_id = '20261219-111111'").fetchone()[0]
                self.assertEqual(vu, "2026-12-20")
            finally:
                conn.close()

    def test_daemon_sentinel_100_turns_zero_reload_and_zero_wal(self) -> None:
        model_dir_str = os.environ.get("MEMCORE_TEST_MODEL_DIR", "").strip()
        if not model_dir_str or not Path(model_dir_str).is_dir():
            self.skipTest("ONNX model absent")

        legacy_db_str = os.environ.get("MEMCORE_TEST_LEGACY_DB", "").strip()
        from memcore.platform.ipc import temp_ipc_dir
        with tempfile.TemporaryDirectory(prefix="memcore_h1_", dir=temp_ipc_dir()) as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.index_dir.mkdir(parents=True, exist_ok=True)
            if legacy_db_str and Path(legacy_db_str).is_file():
                shutil.copy2(legacy_db_str, paths.legacy_db)
                self.assertGreaterEqual(migrate_legacy_single_db(paths.root)["chunks"], 400)
            else:
                paths.observations_dir.mkdir(parents=True, exist_ok=True)
                (paths.observations_dir / "2026-12-19.md").write_text(
                    "# 观察日志 · 2026-12-19\n\n## 今日样本\n\n"
                    "1. **真实向量守护进程压测样本。** 验证 100 轮查询零矩阵重载与零字节 WAL。 "
                    "<!-- mem:id=20261219-aa0001 type=fact -->\n",
                    encoding="utf-8",
                )
                sync_index_db(paths, use_daemon=False)

            sock_path = paths.root / "embed-test.sock"
            env = {**os.environ, "PYTHONPATH": PACKAGE_PARENT}
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "memcore.cli", "daemon", "--vault", str(paths.root), "--model-dir", model_dir_str, "--sock", str(sock_path)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                h0 = None
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    h0 = health_via_daemon(sock_path, timeout=0.5)
                    if h0 and h0.get("ok"):
                        break
                    time.sleep(0.1)
                assert h0 is not None
                if not (legacy_db_str and Path(legacy_db_str).is_file()):
                    sync_res = sync_index_db(paths, use_daemon=True, sock_path=sock_path)
                    self.assertGreaterEqual(sync_res["embedded"], 1)
                    h0 = health_via_daemon(sock_path, timeout=1.0)
                    assert h0 is not None
                reloads_before, rev_before = int(h0["reload_count"]), int(h0["index_rev"])
                for i in range(100):
                    run_session_hook_recall(f"claude:h1-{i}", f"我之前压测真实向量守护进程第{i}次", use_daemon=True, profile_dir=paths.root, sock_path=sock_path)
                h1 = health_via_daemon(sock_path, timeout=1.0)
                assert h1 is not None
                self.assertEqual(int(h1["reload_count"]) - reloads_before, 0)
                self.assertEqual(_wal_size(paths.index_db), 0)
                write_index_rev(paths.index_rev_file, rev_before + 1)
                h2 = health_via_daemon(sock_path, timeout=1.0)
                assert h2 is not None
                self.assertEqual(int(h2["reload_count"]) - reloads_before, 1)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
