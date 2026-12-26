"""External plugin trust, SessionStart and lossless disaster recovery."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from adapter_fixture import SOURCE, approve_tickets, install_tickets
from test_layout import PYTHON_ENV

from memcore.adapters import ExternalStateAdapter, load_adapters
from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.hooks.cli import handle_hook_event
from memcore.ops.rebuild import rebuild_vault
from memcore.platform.fs_acl import check_private
from memcore.storage.index_db import sync_index_db
from memcore.storage.runtime_db import open_runtime_db


class M4AdaptersAndRebuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "tickets.py"
        self.v = VaultPaths.from_dir(Path(tmp.name) / "vault")
        self.v.state_dir.mkdir(parents=True)
        self.v.observations_dir.mkdir()
        self.db, self.snap = install_tickets(self.v, self.source)

    def session(self):
        result = handle_hook_event("codex", "SessionStart", "{}", self.v.root, env={})
        return result["hookSpecificOutput"]["additionalContext"]

    def check_private_file(self, path):
        self.assertEqual(check_private(path)[0], "PASS")
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_full_disaster_rebuild(self):
        paths = self.v
        # Seed bi-temporal observations, working.md & cursors snapshot
        (paths.observations_dir / "2026-12-19.md").write_text(
            "# 观察日志 · 2026-12-19\n\n## 今日样本\n\n"
            "1. **活跃灾备样本。** ChronosKV 灾备测试活跃条目。 <!-- mem:id=20261219-aa0001 type=fact -->\n"
            "2. **历史已取代样本。** 旧方案记录。 <!-- mem:id=20261219-bb0002 type=fact status=superseded by=20261219-aa0001 at=2026-12-19 -->\n"
            "3. **已撤回样本。** 误判条目。 <!-- mem:id=20261219-cc0003 type=fact status=retracted at=2026-12-19 -->\n",
            encoding="utf-8",
        )
        paths.working_md.write_text(
            "# WORKING · 近期热状态\n\n> 最后更新：2026-12-19\n\n"
            "## 近期主线与进展\n- ChronosKV：完成灾备重建演练\n\n"
            "## 近期在纠结的事 / 待定决策\n- 压缩级别：Zstd level 3 vs 5\n\n"
            "## 近期承诺与 DDL\n- 2026-12-30：完成回归验证\n\n"
            "## 近期情绪、作息与生活片段\n- 2026-12-19 状态平稳\n",
            encoding="utf-8",
        )
        paths.cursors_snapshot.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "cursors": {
                        "agy:sess-001": [1766000000.0, 2048, 42],
                        "claude:proj/s2": [1766000100.0, 4096, 88],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sync_index_db(paths, use_daemon=False)

        adapter, = load_adapters(paths)
        self.assertIsInstance(adapter, ExternalStateAdapter)
        self.assertTrue(adapter.restore_from_snapshot()["restored"])
        self.check_private_file(self.snap)
        self.check_private_file(self.db)
        self.assertIn("# Tickets sample-ticket", self.session())

        shutil.rmtree(paths.index_dir)
        for path in paths.root.glob("tickets.sqlite*"):
            path.unlink()
        self.assertFalse(paths.index_dir.exists())
        self.assertFalse(self.db.exists())
        self.assertIn("not_approved", self.session())
        self.check_private_file(approve_tickets(paths, self.source))
        self.assertIn("# Tickets sample-ticket", self.session())
        self.assertFalse(self.db.exists())

        # 3. Full lossless rebuild from pure-text SSOT & snapshots
        rb = rebuild_vault(paths, use_daemon=False)
        self.assertTrue(rb["ok"])
        self.assertTrue(rb["working_bootstrapped"])
        self.assertEqual(rb["cursors_restored"], 2)
        self.assertEqual(rb["index"]["active_chunks"], 1)
        self.assertEqual(rb["index"]["inactive_chunks"], 2)
        self.assertTrue(rb["adapters"]["tickets"]["restored"])

        # Verify index.sqlite bi-temporal integrity
        ic = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
        try:
            self.assertEqual(ic.execute("SELECT count(*) FROM chunks").fetchone()[0], 3)
            self.assertEqual(ic.execute("SELECT count(*) FROM chunks_fts").fetchone()[0], 1)
            self.assertEqual(
                ic.execute("SELECT status FROM chunks WHERE mem_id = '20261219-bb0002'").fetchone()[0],
                "superseded",
            )
        finally:
            ic.close()

        # Verify runtime.sqlite cursors (agy -> antigravity)
        rc = open_runtime_db(paths.runtime_db)
        try:
            st_type = rc.execute("SELECT source_type FROM cursors WHERE source_key = 'agy:sess-001'").fetchone()[0]
            self.assertEqual(st_type, "antigravity")
        finally:
            rc.close()

        self.check_private_file(self.db)
        with closing(connect_sqlite_ro(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual(db.execute("SELECT title FROM tickets").fetchall(), [("sample-ticket",)])

    def test_session_and_validated_hints(self):
        self.v.profile_md.write_text("# PROFILE\n\n## 1 身份\n- Lin Zhou\n", encoding="utf-8")
        with closing(open_runtime_db(self.v.runtime_db)) as db, db:
            hints = [{"title": t} for t in ("sample-ticket", "unknown", "sample-ticket")]
            db.execute("INSERT OR REPLACE INTO meta VALUES ('pending_ddl_hints',?)", (json.dumps(hints),))
        ctx = self.session()
        self.assertIn("Lin Zhou", ctx)
        self.assertIn("# Tickets sample-ticket", ctx)
        self.assertIn("[ddl-sync-hint]", ctx)
        self.assertEqual(ctx.count("review sample-ticket"), 1)
        self.assertNotIn("unknown", ctx)
        self.assertIn("勿自行改库", ctx)
        self.assertNotIn("[adapter-warning]", ctx)
        self.v.config_toml.write_text("[adapters.tickets]\nenabled=false\n")
        self.assertEqual(load_adapters(self.v), [])
        self.assertNotIn("sample-ticket", self.session())

    def test_cli_fails_on_missing_approval_or_invalid_result(self):
        (self.v.index_dir / "trusted_adapters.json").unlink()
        for result, error in [(None, "not_approved"), ("[]", "restore_failed"),
                              ('{"restored": True, "ok": False}', "restore_failed"),
                              ('{"reason": "db_already_exists", "ok": False}', "restore_failed"),
                              ('{"restored": False, "ok": True}', None)]:
            with self.subTest(result=result):
                if result:
                    code = SOURCE.split("    def restore_from_snapshot")[0]
                    install_tickets(self.v, self.source, code + "    def restore_from_snapshot(self): return " + result)
                proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", "rebuild",
                                       "--vault", str(self.v.root), "--no-daemon"],
                                      env=PYTHON_ENV, capture_output=True, text=True)
                self.assertEqual(proc.returncode, int(bool(error)), proc.stderr)
                data = json.loads(proc.stdout)
                self.assertEqual(data["ok"], not error)
                self.assertEqual(data["adapter_errors"], [{"name": "tickets", "error": error}] if error else [])

    def test_lightweight_imports(self):
        code = (
            "import json, sys; import memcore.hooks.cli; import memcore.adapters; import memcore.state.context_renderer; "
            "print(json.dumps([m for m in ('numpy','onnxruntime','tokenizers','socketserver') if m in sys.modules]))"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            env=PYTHON_ENV,
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(proc.stdout.strip()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
