import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.doctor import check_hook_errors, check_nightly_runs, check_recall_logs


class PersonalDoctor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.index_dir.mkdir()
        self.now = datetime.now(SHANGHAI_TZ)

    def stamp(self, days=0):
        return (self.now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    def logs(self, rows):
        db = sqlite3.connect(self.v.runtime_db)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE recall_logs(ts,mode,elapsed_ms,hit_count)")
        db.executemany("INSERT INTO recall_logs VALUES (?,?,?,?)", rows)
        db.commit()
        return db

    def test_short_circuit(self):
        t = self.stamp()
        self.logs([(t, "hybrid", n, 1) for n in (12, 18, 22, 150)]
                  + [(t, "policy_short_circuit", 1, 0)] * 96)
        status, msg = check_recall_logs(self.v, p95_warn_ms=100)
        self.assertEqual(status, "WARN")
        for part in ("7d_rows=100 active=4 ", "policy_short_circuit=96 ", "p50=18.0ms p95=150.0ms",
                     "avg_hits=1.00 active_empty=0"):
            self.assertIn(part, msg)
        self.assertEqual(check_recall_logs(self.v, p95_warn_ms=150)[0], "PASS")

    def test_groups(self):
        modes = ["hybrid_v4"] * 6 + ["hybrid_rerank", "hybrid"] + ["bm25_fallback"] * 2
        self.logs([(self.stamp(), m, 2, 0) for m in modes + ["skipped", "no_db", "private"]]
                  + [(self.stamp(d), "hybrid", 999, 2) for d in (8, -1)])
        status, msg = check_recall_logs(self.v)
        self.assertEqual(status, "WARN")
        self.assertIn("7d_rows=13 active=10 skipped=1 policy_short_circuit=0 no_db=1 unknown=1", msg)
        self.assertIn("fallback=2 (20.0%)", msg)
        self.assertIn("active_empty=10", msg)
        self.assertNotIn("private", msg)
        self.assertEqual(check_recall_logs(self.v, fb_warn=.2)[0], "PASS")

    def test_recall_warn_preserves_window_and_shows_recent_activity(self):
        db = self.logs([(self.stamp(2), "hybrid", 230, 1), (self.stamp(), "skipped", 500, 0)])
        status, detail = check_recall_logs(self.v)
        self.assertEqual(status, "WARN")
        self.assertIn("p95=230.0ms", detail)
        self.assertIn("recent_1d_active=0 recent_1d_p95=N/A", detail)
        db.execute("INSERT INTO recall_logs VALUES (?, 'bm25_fallback', 12, 1)", (self.stamp(),))
        db.commit()
        status, detail = check_recall_logs(self.v)
        self.assertEqual(status, "WARN")
        self.assertIn("recent_1d_active=1 recent_1d_p95=12.0ms recent_1d_fallback=1", detail)
        self.assertNotIn("recent_1d", check_recall_logs(self.v, days=1)[1])

    def test_hook_error_window(self):
        db = self.logs([])
        db.execute("CREATE TABLE hook_errors(ts,client,error_type)")
        db.executemany("INSERT INTO hook_errors VALUES (?, 'codex', 'TestError')",
                       [(self.stamp(d),) for d in (8, 2, -1)])
        db.commit()
        status, detail = check_hook_errors(self.v)
        self.assertEqual(status, "WARN")
        self.assertIn("7d_errors=1", detail)
        self.assertIn("recent_1d_errors=0", detail)
        self.assertEqual(check_hook_errors(self.v, days=1), ("PASS", "1d_errors=0"))
        db.execute("INSERT INTO hook_errors VALUES (?, 'codex', 'TestError')", (self.stamp(),))
        db.commit()
        status2, detail2 = check_hook_errors(self.v)
        self.assertIn("recent_1d_errors=1", detail2)
        self.assertIn("1d_errors=1", check_hook_errors(self.v, days=1)[1])
        from memcore.ui.views_ui import sanitize_doctor_checks
        sanitized = sanitize_doctor_checks([("hook-errors", status2, detail2)])[0]
        self.assertEqual(sanitized["metrics"], {"7d_errors": 2, "recent_1d_errors": 1})
        self.assertNotIn("TestError", str(sanitized))

    def test_hook_error_schema_failure_is_not_legacy(self):
        db = self.logs([])
        self.assertEqual(check_hook_errors(self.v)[0], "PASS")
        db.execute("CREATE TABLE hook_errors(ts)")
        self.assertEqual(check_hook_errors(self.v), ("WARN", "hook_errors read failed"))

    def test_inactive(self):
        self.logs([(self.stamp(), "skipped", 1, 0)])
        self.assertIn("active=0 skipped=1", check_recall_logs(self.v)[1])
        self.assertIn("fallback=0 (N/A) p50=N/A p95=N/A avg_hits=N/A", check_recall_logs(self.v)[1])

    def test_unavailable(self):
        self.assertEqual(check_recall_logs(self.v), ("WARN", "runtime db missing"))
        self.assertFalse(self.v.runtime_db.exists())
        self.v.runtime_db.touch()
        self.assertEqual(check_recall_logs(self.v), ("WARN", "recall_logs table missing"))
        db = self.logs([])
        self.assertIn("7d_rows=0 active=0", check_recall_logs(self.v)[1])
        db.execute("BEGIN EXCLUSIVE")
        self.assertEqual(check_recall_logs(self.v), ("WARN", "recall_logs lock timeout"))
        self.assertEqual(check_hook_errors(self.v), ("WARN", "hook_errors lock timeout"))

    def test_locked_cli(self):
        db = self.logs([])
        db.execute("BEGIN EXCLUSIVE")
        proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", "doctor",
                               "--vault", str(self.v.root), "--codex-dir", str(self.v.root / "empty")],
                              capture_output=True, text=True, timeout=20)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertRegex(proc.stdout, r"\[WARN\] recall-logs\s+recall_logs lock timeout")

    def test_daily_prompt(self):
        db = sqlite3.connect(self.v.runtime_db)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE runs(id INTEGER PRIMARY KEY,run_at,status,prompt_tokens,summary,turns_extracted)")
        db.executemany("INSERT INTO runs VALUES(NULL,?,?,?,'private',0)", [
            (self.stamp(8), "input_blocked", 0), (self.stamp(1), "ok", 999),
            (self.stamp(), "ok", 120), (self.stamp(), "ok", 80),
            (self.stamp(), "input_blocked", 0), (self.stamp(), "noop", 0)])
        db.commit()
        status, msg = check_nightly_runs(self.v)
        self.assertEqual(status, "PASS")
        self.assertIn("7d_input_blocked_rows=1 today_prompt_tokens=200", msg)
        self.assertNotIn("private", msg)
