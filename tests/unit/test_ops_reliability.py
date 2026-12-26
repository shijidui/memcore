import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.doctor import check_cursors_backup, check_nightly_runs
from memcore.ops.nightly import run_nightly
from memcore.ops.status import record
from memcore.retrieval.pipeline import retrieve_v4, run_session_hook_recall_v4
from memcore.state.entities import EntityRegistry, EntitySpec
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.index_sync import sync_index_db


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()

    def sql(self, sql):
        db = connect_sqlite_ro(self.v.runtime_db)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_health_status(self):
        for status in ("stage1_fail_closed", "nli_fail_closed", "partial_error",
                       "dirty_managed_tree", "git_sync_failed", "error", "unknown"):
            record(self.v, status)
            self.assertEqual(check_nightly_runs(self.v)[0], "FAIL", status)
        for status in ("daily_budget_exceeded", "network_backoff"):
            record(self.v, status)
            self.assertEqual(check_nightly_runs(self.v)[0], "WARN")
        for status in ("ok", "noop", "backfill"):
            record(self.v, status)
            self.assertEqual(check_nightly_runs(self.v)[0], "PASS")
        with patch("memcore.ops.nightly.git_sync_vault", return_value={"ok": False}):
            result = run_nightly(self.v.root, sources="", use_daemon=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "git_sync_failed")
        self.assertEqual(self.sql("select status from runs order by id desc limit 1"), [("git_sync_failed",)])
        record(self.v, "ok")
        self.assertEqual(check_nightly_runs(self.v)[0], "FAIL")

    def index(self):
        v = self.v
        v.observations_dir.mkdir()
        (v.observations_dir / "2030-01-01.md").write_text(
            "## 今日样本\n1. 我的项目缓存淘汰策略硬件加速 <!-- mem:id=lex type=fact -->\n"
            "2. 另一个决定 <!-- mem:id=ent type=project_decision ent=ent_demo -->\n")
        sync_index_db(v, use_daemon=False)

    def test_repeat_window(self):
        self.index()
        for ts in (10, 11, 86410):
            run_session_hook_recall_v4("codex:test", "我的项目缓存淘汰策略硬件加速", use_daemon=False,
                                       profile_dir=self.v.root, now_ts=ts, env={})
        self.assertEqual(self.sql("select turn_seq from hook_dedup"), [(2,)])
        self.assertEqual(self.sql("select count(*) from recall_logs where skip_reason='duplicate_input'"), [(1,)])
        self.assertEqual(self.sql("select hit_ids from recall_logs order by id desc limit 1"), [("lex",)])

    def test_missing_vectors(self):
        self.index()
        reg = EntityRegistry([EntitySpec("ent_demo", "Demo", ("DemoRepo",), (), ())])
        for q, mid in (("我的项目缓存淘汰策略硬件加速", "lex"), ("DemoRepo 的相关进展", "ent")):
            for daemon in (None, {"candidates": []}, {"candidates":[{"mem_id":"other","text":"other","fused":0.51}]}):
                with patch("memcore.retrieval.pipeline.retrieve_via_daemon", return_value=daemon):
                    res = retrieve_v4(q, self.v.root, registry=reg, env={})
                    self.assertIn(mid, [h["mem_id"] for h in res["hits"]])
                    self.assertNotIn(mid, [h["mem_id"] for h in retrieve_v4(
                        q, self.v.root, registry=reg, env={}, exclude_ids={mid})["hits"]])

    def test_preview_no_writes(self):
        v = self.v
        record(v, "ok")
        log = v.root / "big.log"
        log.write_bytes(b"a"*2100000)
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in v.root.rglob("*") if p.is_file()}
        before = snapshot()
        for flag in ("dry_run", "sample_run"):
            run_nightly(v.root, sources="", hourly_check=True, log_file=log, **{flag: True})
            self.assertEqual(before, snapshot())

    def test_status_after_ingest(self):
        from memcore.providers.llm import ScriptedLLMProvider
        v = self.v
        source = v.root / "one.jsonl"
        source.write_text(json.dumps({"type":"response_item", "payload":{
            "role":"user", "type":"message", "content":"这次要把项目中的所有公开资料重新归档整理"}}))
        kwargs = dict(sources="codex", use_daemon=False,
                      source_overrides={"codex_glob": str(source), "imports_path": v.root / "absent"})
        res = run_nightly(v.root, provider=ScriptedLLMProvider(["{}", "{}"]), **kwargs)
        self.assertEqual(res["status"], "stage1_fail_closed")
        self.assertEqual(check_nightly_runs(v)[0], "FAIL")
        self.assertEqual(self.sql("select count(*) from cursors"), [(0,)])
        with patch("memcore.ops.nightly.git_sync_vault", return_value={"ok":False}):
            model = ScriptedLLMProvider(['{"memory_candidates":[],"working_ops":[]}'])
            res = run_nightly(v.root, provider=model, **kwargs)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "git_sync_failed")
        self.assertEqual(self.sql("select status from runs order by id desc limit 1"), [("git_sync_failed",)])
        self.assertEqual(check_nightly_runs(v)[0], "FAIL")

    def test_snapshot_only_git(self):
        v = self.v
        def git(*args):
            return subprocess.check_output(["git", "-C", str(v.root), *args], text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Sandbox")
        git("config", "user.email", "sandbox@example.invalid")
        (v.state_dir / "life_snapshot.json").write_text("{}")
        result = run_nightly(v.root, sources="", use_daemon=False)
        self.assertTrue(result["ok"])
        self.assertEqual(git("show", "--format=", "--name-only", "HEAD"), "state/life_snapshot.json")
        self.assertEqual(self.sql("select status from runs"), [("noop",)])

    def test_cursor_progress(self):
        v = self.v
        FourStepCommitter(v, False).commit(cursor_updates=[dict(source_key="agy:x", last_line=17)])
        self.assertEqual(check_cursors_backup(v)[0], "PASS")
        for key, n in [("agy:y", 17), ("agy:x", 16)]:
            v.cursors_snapshot.write_text(json.dumps({"cursors": {key: [0,0,n]}}))
            self.assertEqual(check_cursors_backup(v)[0], "WARN")

    def test_readonly_missing(self):
        p = self.v.root / ("test#file.sqlite" if os.name == "nt" else "test?file.sqlite")
        with self.assertRaises(FileNotFoundError):
            connect_sqlite_ro(p)
        self.assertFalse(p.exists())
        sqlite3.connect(p).close()
        db = connect_sqlite_ro(p)
        with self.assertRaises(sqlite3.OperationalError):
            db.execute("create table writes(x)")
        db.close()
