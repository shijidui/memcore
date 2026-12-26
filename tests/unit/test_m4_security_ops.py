"""M4 Security, Forget/Undo, Concurrent Drift, Permissions, Hourly/Backoff, Git Guard & Hygiene Tests."""

from __future__ import annotations

import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from test_layout import PACKAGE_PARENT, HOME_PATH, source_directory

REPO_ROOT = Path(__file__).resolve().parents[2]

from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.doctor import run_doctor
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn
from memcore.ops.forget_undo import forget_memory, undo_transaction
from memcore.ops.git_sync import check_dirty_managed_tree, git_sync_vault, rotate_log_file
from memcore.ops.launchd import build_daemon_plist, build_nightly_plist, plist_to_xml
from memcore.ops.nightly import probe_endpoint_reachable, run_nightly, should_run_hourly_check
from memcore.ops.permissions import enforce_vault_permissions
from memcore.providers.llm import LLMResponse, ScriptedLLMProvider
from memcore.retrieval.pipeline import retrieve_v4
from memcore.storage.index_db import sync_index_db
from memcore.storage.locks import FileDriftError
from memcore.storage.runtime_db import open_runtime_db


class M4SecurityAndOpsTests(unittest.TestCase):
    def test_forget_undo_reversible_soft_retraction_and_concurrent_ingest_drift(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memcore_m4_fg_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            (paths.state_dir / "entities.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entities": [
                            {
                                "entity_id": "ent_chronoskv",
                                "name": "ChronosKV",
                                "aliases": ["ChronosKV"],
                                "anchors": ["WalSegment"],
                                "workspace_globs": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            obs = paths.observations_dir / "2026-12-19.md"
            obs.write_text(
                "# 观察日志 · 2026-12-19\n\n## 今日样本\n\n"
                "1. **ChronosKV 写前日志规范。** 规定 WalSegment 启用硬件 CRC32C 校验。 "
                "<!-- mem:id=20261219-ab1234 type=hard_constraint ent=ent_chronoskv -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)

            # 1. Forget -> soft retraction in-place, 0 FTS & 0 recall
            fg = forget_memory(paths, "20261219-ab1234", reason="误提炼撤回", use_daemon=False, today="2026-12-20")
            self.assertTrue(fg["ok"])
            tx_id = fg["tx_id"]
            self.assertTrue(tx_id.startswith("tx-"))
            # Double forget on a different day/reason must be strictly idempotent without adding duplicate undo rows
            fg_dup = forget_memory(paths, "20261219-ab1234", reason="第二次重复撤回", use_daemon=False, today="2026-12-21")
            self.assertTrue(fg_dup["already_retracted"])
            self.assertEqual(fg_dup["tx_id"], "")
            md_after = obs.read_text(encoding="utf-8")
            self.assertIn("id=20261219-ab1234", md_after)
            self.assertIn("status=retracted", md_after)
            self.assertIn("ChronosKV 写前日志规范", md_after, "Markdown line must never be physically deleted")

            ic = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                self.assertEqual(ic.execute("SELECT status FROM chunks WHERE mem_id = '20261219-ab1234'").fetchone()[0], "retracted")
                self.assertEqual(ic.execute("SELECT count(*) FROM chunks_fts WHERE mem_id = '20261219-ab1234'").fetchone()[0], 0)
            finally:
                ic.close()
            r_after_fg = retrieve_v4("ChronosKV WalSegment CRC32C 校验规范", profile_dir=paths.root, use_daemon=False)
            self.assertEqual(r_after_fg["hits"], [])

            # 2. Undo -> restores original active line & recall immediately
            un = undo_transaction(paths, tx_id, use_daemon=False)
            self.assertTrue(un["ok"])
            self.assertNotIn("status=retracted", obs.read_text(encoding="utf-8"))
            r_after_un = retrieve_v4("ChronosKV WalSegment CRC32C 校验规范", profile_dir=paths.root, use_daemon=False)
            self.assertEqual([h["mem_id"] for h in r_after_un["hits"]], ["20261219-ab1234"])

            # 3. Concurrent forget during slow Stage 1 LLM -> run_ingest_batch aborts with FileDriftError!
            sess = RawSessionInput("agy:c1", [Turn(1, "2026-12-19 20:00", "user", "补充 ChronosKV 缓存淘汰策略选 S3-FIFO")])
            cand = {
                "section": "sample", "source_id": "agy:c1", "event_date": "2026-12-19",
                "memory_type": "project_decision", "title": "缓存淘汰策略",
                "fact": "补充 ChronosKV 缓存淘汰策略选 S3-FIFO。", "entity_ids": ["ent_chronoskv"],
                "evidence_spans": [{"turn_idx": 0, "quote": "补充 ChronosKV 缓存淘汰策略选 S3-FIFO"}],
            }

            def _concurrent_forget(_msgs: list[dict[str, str]]) -> LLMResponse:
                forget_memory(paths, "20261219-ab1234", reason="并发撤回", use_daemon=False, today="2026-12-20")
                return LLMResponse(json.dumps({"memory_candidates": [cand], "working_ops": []}), prompt_tokens=450)

            ext_llm = ScriptedLLMProvider(handler=_concurrent_forget)
            nli_llm = ScriptedLLMProvider([LLMResponse(json.dumps({"verdict": "ENTAILED", "reason": "ok"}), prompt_tokens=150)])
            with self.assertRaises(FileDriftError):
                run_ingest_batch(paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, today="2026-12-19")
            # Forget state MUST survive untouched!
            self.assertIn("status=retracted", obs.read_text(encoding="utf-8"))

    def test_permissions_doctor_fail_then_pass_and_launchd_plists(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memcore_m4_perm_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.profile_md.write_text("# PROFILE\n", encoding="utf-8")
            os.chmod(paths.profile_md, 0o644)

            doc1 = dict((name, status) for name, status, _ in run_doctor(vault_dir=paths.root))
            self.assertEqual(doc1["permissions"], "FAIL")

            enforce_vault_permissions(paths)
            doc2 = dict((name, status) for name, status, _ in run_doctor(vault_dir=paths.root))
            self.assertEqual(doc2["permissions"], "PASS")

            # Verify zero-hardcoded-path launchd plists (3600s nightly + KeepAlive daemon)
            n_dict = build_nightly_plist(paths.root, installed=False)
            d_dict = build_daemon_plist(paths.root, installed=False)
            self.assertEqual(n_dict["StartInterval"], 3600)
            self.assertIn("--hourly-check", n_dict["ProgramArguments"])
            self.assertIn("PYTHONPATH", n_dict["EnvironmentVariables"])
            self.assertTrue(d_dict["KeepAlive"])
            self.assertIn("PYTHONPATH", d_dict["EnvironmentVariables"])
            parsed_xml = plistlib.loads(plist_to_xml(n_dict).encode("utf-8"))
            self.assertEqual(parsed_xml["StartInterval"], 3600)
            self.assertEqual(parsed_xml["StartCalendarInterval"], {"Hour": 23, "Minute": 30})
            self.assertIn("--hourly-check", parsed_xml["ProgramArguments"])

    def test_hourly_check_offline_backoff_log_rotation_and_git_dirty_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memcore_m4_ops_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.state_dir.mkdir(parents=True, exist_ok=True)

            # 1. Log rotation at max_bytes threshold
            log_p = paths.index_dir / "logs" / "nightly.log"
            log_p.parent.mkdir(parents=True, exist_ok=True)
            log_p.write_text("X" * 2048, encoding="utf-8")
            self.assertTrue(rotate_log_file(log_p, max_bytes=1024, backups=3))
            self.assertTrue(log_p.with_name("nightly.log.1").is_file())
            self.assertFalse(log_p.exists())

            # 2. Hourly-check skips <50ms when already ran recently
            rt = open_runtime_db(paths.runtime_db)
            try:
                rt.execute("INSERT INTO runs(run_at, status, turns_extracted) VALUES ('2026-12-20 10:00:00', 'ok', 5)")
                rt.commit()
            finally:
                rt.close()
            due_soon, _ = should_run_hourly_check(paths, now_dt=datetime(2026, 12, 20, 14, 0, tzinfo=SHANGHAI_TZ))
            due_next, _ = should_run_hourly_check(paths, now_dt=datetime(2026, 12, 21, 9, 0, tzinfo=SHANGHAI_TZ))
            self.assertFalse(due_soon)
            self.assertTrue(due_next)
            skip_res = run_nightly(paths.root, hourly_check=True, now_dt=datetime(2026, 12, 20, 14, 0, tzinfo=SHANGHAI_TZ))
            self.assertEqual(skip_res["status"], "hourly_skip")

            # 3. 2s offline backoff records run without advancing cursors
            ok_probe, _ = probe_endpoint_reachable("http://127.0.0.1:1", timeout=0.2)
            self.assertFalse(ok_probe)
            codex_dir = paths.root / "fake_codex"
            codex_dir.mkdir()
            (codex_dir / "rollout-2026-12-20T10-00-00-11111111-2222-3333-4444-555555555555.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "11111111-2222-3333-4444-555555555555", "cwd": "/workspace/ChronosKV"}}) + "\n"
                + json.dumps({"timestamp": "2026-12-20T02:00:00Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "今天决定把 ChronosKV 的 WAL 校验改为硬件 CRC32C 并在压测中验证一致性"}]}}) + "\n",
                encoding="utf-8",
            )
            bo_res = run_nightly(
                paths.root,
                sources="codex",
                base_url="http://127.0.0.1:1",
                no_commit=True,
                use_daemon=False,
                source_overrides={"codex_glob": str(codex_dir / "*.jsonl"), "imports_path": codex_dir / "none.json"},
            )
            self.assertEqual(bo_res["status"], "network_backoff")
            self.assertEqual(bo_res["cursors_advanced"], 0)

            # 4. Git dirty-tree guard & no-sqlite staging
            subprocess.run(["git", "init", "-q", str(paths.root)], check=True)
            subprocess.run(["git", "-C", str(paths.root), "config", "user.email", "test@memcore.local"], check=True)
            subprocess.run(["git", "-C", str(paths.root), "config", "user.name", "MemCore Test"], check=True)
            paths.profile_md.write_text("# PROFILE\n", encoding="utf-8")
            (paths.root / "life").mkdir(exist_ok=True)
            (paths.root / "life" / "life.sqlite").write_bytes(b"sqlite-dummy")
            subprocess.run(["git", "-C", str(paths.root), "add", "PROFILE.md"], check=True)
            subprocess.run(["git", "-C", str(paths.root), "commit", "-q", "-m", "init"], check=True)

            # External uncommitted edit to PROFILE.md blocks auto-commit when allowed_paths only lists working.md
            paths.profile_md.write_text("# PROFILE user draft\n", encoding="utf-8")
            paths.working_md.write_text("# WORKING\n", encoding="utf-8")
            self.assertEqual(check_dirty_managed_tree(paths.root, {"working.md"}), ["PROFILE.md"])
            (paths.state_dir / "life_snapshot.json").write_text('{"ok":true}\n', encoding="utf-8")
            self.assertEqual(check_dirty_managed_tree(paths.root, {"state/life_snapshot.json", "PROFILE.md", "working.md"}), [])
            g_block = git_sync_vault(paths.root, allowed_paths=["working.md"], push=False)
            self.assertEqual(g_block["skipped_reason"], "dirty_managed_tree")

            # Clean sync stages managed text only and NEVER stages life/life.sqlite
            g_ok = git_sync_vault(paths.root, push=False)
            self.assertTrue(g_ok["committed"])
            self.assertNotIn("life/life.sqlite", g_ok["staged_paths"])

            # Noop nightly records 'noop' in runs so immediate --hourly-check skips, and pre-dirty tree blocks auto-commit
            noop_dir = paths.root / "empty_codex"
            noop_dir.mkdir()
            paths.profile_md.write_text("# PROFILE uncommitted manual draft\n", encoding="utf-8")
            np_res = run_nightly(
                paths.root,
                sources="codex",
                use_daemon=False,
                source_overrides={"codex_glob": str(noop_dir / "*.jsonl"), "imports_path": noop_dir / "none.json"},
            )
            self.assertEqual(np_res["status"], "noop")
            skip_after_noop = run_nightly(paths.root, hourly_check=True)
            self.assertEqual(skip_after_noop["status"], "hourly_skip")

            # 5. Anti-drift hourly-check around 23:30 anchor (never drifts 4h earlier each day)
            rt2 = open_runtime_db(paths.runtime_db)
            try:
                rt2.execute("DELETE FROM runs")
                rt2.execute("INSERT INTO runs(run_at, status, turns_extracted) VALUES ('2026-12-20 23:45:00', 'ok', 10)")
                rt2.commit()
            finally:
                rt2.close()
            self.assertFalse(should_run_hourly_check(paths, now_dt=datetime(2026, 12, 21, 20, 23, tzinfo=SHANGHAI_TZ))[0])
            self.assertTrue(should_run_hourly_check(paths, now_dt=datetime(2026, 12, 21, 23, 35, tzinfo=SHANGHAI_TZ))[0])
            rt3 = open_runtime_db(paths.runtime_db)
            try:
                rt3.execute("DELETE FROM runs")
                rt3.execute("INSERT INTO runs(run_at, status, turns_extracted) VALUES ('2026-12-20 23:20:00', 'ok', 10)")
                rt3.commit()
            finally:
                rt3.close()
            self.assertFalse(should_run_hourly_check(paths, now_dt=datetime(2026, 12, 20, 23, 35, tzinfo=SHANGHAI_TZ))[0])

    def test_cli_forwards_nightly_and_profile_flags_without_remainder_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memcore_m4_cli_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.profile_md.write_text("# PROFILE\n\n## 9 待核对提案\n\n（暂无）\n", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": PACKAGE_PARENT}

            p_nt = subprocess.run(
                [
                    sys.executable, "-B", "-m", "memcore.cli", "nightly",
                    "--vault", str(paths.root), "--hourly-check", "--dry-run", "--since-days", "7", "--max-batches", "3",
                ],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_nt.returncode, 0, f"nightly CLI failed: {p_nt.stderr}")
            self.assertEqual(json.loads(p_nt.stdout)["status"], "dry_run")

            p_pr = subprocess.run(
                [sys.executable, "-B", "-m", "memcore.cli", "profile", "--vault", str(paths.root), "proposals", "list"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_pr.returncode, 0, f"profile CLI failed: {p_pr.stderr}")
            self.assertEqual(json.loads(p_pr.stdout)["pending_count"], 0)

    def test_m4_monolith_hygiene_line_limits_zero_rc_scraping_and_zero_hardcoded_paths(self) -> None:
        py_targets = [
            *sorted(source_directory(REPO_ROOT).rglob("*.py")),
            *sorted((REPO_ROOT / "bin").glob("*.py")),
            *sorted((REPO_ROOT / "tests" / "unit").glob("*.py")),
        ]
        for p in py_targets:
            n_lines = len(p.read_text(encoding="utf-8").splitlines())
            self.assertLess(n_lines, 350, f"{p.name} has {n_lines} lines (>= 350)")

        rc_pat = re.compile(r"\.zshrc|\.zshenv|\.zprofile|zsh\s+-lc")
        for p in [*sorted(source_directory(REPO_ROOT).rglob("*.py")), *sorted((REPO_ROOT / "bin").glob("*.py"))]:
            self.assertIsNone(rc_pat.search(p.read_text(encoding="utf-8")), f"Shell rc scraping found in {p.name}")

        user_pat = HOME_PATH
        all_scan = [
            *py_targets,
            *[p for p in sorted((REPO_ROOT / "tests").rglob("*")) if p.is_file() and "__pycache__" not in p.parts],
        ]
        if (REPO_ROOT / "pyproject.toml").is_file():
            all_scan.append(REPO_ROOT / "pyproject.toml")
        for p in all_scan:
            self.assertIsNone(user_pat.search(p.read_text(encoding="utf-8", errors="replace")), f"Hardcoded path in {p.name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
