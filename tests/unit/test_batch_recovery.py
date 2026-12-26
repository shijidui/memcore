import json
import os
from memcore.platform.fs_acl import check_private
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from adapter_fixture import install_tickets
from memcore.config import VaultPaths
from memcore.ingest.reconciler import prepare_reconcile_writes
from memcore.ops.nightly import run_nightly
from memcore.ops.rebuild import rebuild_vault
from memcore.storage.batch import manifest
from memcore.storage.crash_protocol import FourStepCommitter, reconcile_crash_state


class BatchRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.observations_dir.mkdir()
        self.v.state_dir.mkdir()

    def test_file_boundary_replay(self):
        v = self.v
        for n in range(3):
            def stop(stage):
                if stage == f"after_ssot_file_{n}":
                    raise InterruptedError
            writes = {v.observations_dir / f"2030-01-0{i}.md":
                      f"## 今日样本\n1. sample {n} daily <!-- mem:id=id{i} type=fact src=agy:a@L1-L2 -->\n"
                      for i in (1, 2)}
            writes[v.working_md] = f"task {n}"
            with self.assertRaises(InterruptedError):
                FourStepCommitter(v, use_daemon=False, fault_injector=stop).commit(writes)
            self.assertTrue(manifest(v).exists())
            reconcile_crash_state(v, False)
            self.assertFalse(manifest(v).exists())
            self.assertFalse(reconcile_crash_state(v, False)["reconciled"])
            for path, text in writes.items():
                self.assertEqual(path.read_text(), text)
            db = sqlite3.connect(v.index_db)
            self.assertEqual(db.execute("select mem_id from chunks order by mem_id").fetchall(), [("id1",), ("id2",)])
            db.close()

    def test_rebuild_progress(self):
        v = self.v
        FourStepCommitter(v, False).commit(cursor_updates=[
            dict(source_key="agy:x", last_mtime=100, last_size=100, last_line=100)])
        v.cursors_snapshot.write_text(json.dumps({"cursors": {"agy:x": [30, 30, 30]}}))
        for force, expected in [(False, 100), (True, 30)]:
            result = rebuild_vault(v, False, force=force)
            self.assertEqual(result["cursor_conflicts"], [] if force else ["agy:x"])
            db = sqlite3.connect(v.runtime_db)
            self.assertEqual(db.execute("select last_line from cursors").fetchone()[0], expected)
            db.close()

    def test_unchanged_observation(self):
        v = self.v
        p = v.observations_dir / "2030-01-01.md"
        p.write_bytes("## 今日样本\n1. text\n".encode("utf-8"))
        inode = p.stat().st_ino
        writes, _ = prepare_reconcile_writes([], v)
        self.assertEqual(writes, {})
        FourStepCommitter(v, False).commit({p: p.read_bytes().decode("utf-8")})
        self.assertEqual(p.stat().st_ino, inode)
        self.assertFalse(v.ssot_rev_file.exists())

    def test_dirty_blocks_cursor(self):
        v = self.v
        subprocess.run(["git", "init", "-q", str(v.root)], check=True)
        v.working_md.write_text("draft")
        p = v.root / "test.jsonl"
        p.write_text(json.dumps({"type": "response_item", "payload": {
            "role": "user", "type": "message", "content": "请整理最近一个月的公开项目与工作计划"}}))
        result = run_nightly(v.root, sources="codex", use_daemon=False, source_overrides={
            "codex_glob":str(p), "imports_path": v.root / "absent"})
        self.assertEqual(result["status"], "dirty_managed_tree")
        self.assertEqual(v.working_md.read_text(), "draft")
        db = sqlite3.connect(v.runtime_db)
        self.assertEqual(db.execute("select status from runs").fetchall(), [("dirty_managed_tree",)])
        self.assertEqual(db.execute("select count(*) from cursors").fetchone(), (0,))
        db.close()

    def test_atomic_plugin_restore(self):
        v = self.v
        p, snap = install_tickets(v, v.root / "tickets.py")
        for invalid in ("{", '{"items":[{"title":"partial"},{}]}'):
            snap.write_text(invalid)
            result = rebuild_vault(v, False)
            self.assertFalse(result["ok"])
            self.assertEqual(result["adapter_errors"], [{"name": "tickets", "error": "restore_failed"}])
            self.assertFalse(p.exists())
            self.assertEqual(list(v.root.glob("tickets.sqlite*")), [])
        snap.write_text('{"items":[{"title":"original"}]}')
        self.assertTrue(rebuild_vault(v, False)["ok"])
        self.assertEqual(check_private(p)[0], "PASS")
        if os.name == "posix":
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        before = p.read_bytes()
        snap.write_text('{"items":[{"title":"replacement"}]}')
        result = rebuild_vault(v, False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["adapters"]["tickets"], {"reason": "db_already_exists"})
        self.assertEqual(p.read_bytes(), before)
        db = sqlite3.connect(p)
        try:
            self.assertEqual(db.execute("SELECT title FROM tickets").fetchall(), [("original",)])
        finally:
            db.close()
