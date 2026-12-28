"""Real CLI and fault injection against disposable legacy databases."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_layout import PYTHON_ENV
from memcore.config import VaultPaths
from memcore.doctor_index import check_hook_sources
from memcore.onboarding.init_cmd import PROFILE, WORKING
from memcore.ops.permissions import enforce_vault_permissions
from memcore.retrieval.tokenizer import tokenize_for_fts
from memcore.storage.batch import manifest
from memcore.storage.index_db import ensure_index_schema, migrate_legacy_single_db, sync_index_db
from memcore.storage.locks import VaultWriteLock
from memcore.storage.migration_guard import UnsafeSplit
from memcore.storage.obs_parser import parse_observation_file
from memcore.storage.runtime_db import open_runtime_db

Q = "我之前记录的 Glassport relay ticket 是什么？"
BODY = "## 今日样本\n1. **Alpha** Glassport relay ticket RJ41. <!-- src: agy:55e2d15f -->\n"


class SplitSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.v = v = VaultPaths.from_dir(self.home / "vault")
        v.observations_dir.mkdir(parents=True)
        v.index_dir.mkdir()
        v.state_dir.mkdir()
        v.profile_md.write_text(PROFILE, encoding="utf-8")
        v.working_md.write_text(WORKING, encoding="utf-8")
        self.file = v.observations_dir / "2026-12-25.md"
        self.file.write_text(BODY, encoding="utf-8")
        c, = parse_observation_file(self.file)
        with closing(sqlite3.connect(v.legacy_db)) as db:
            db.executescript("""
                CREATE TABLE chunks(chunk_id TEXT PRIMARY KEY, doc_path TEXT, doc_date TEXT, section TEXT,
                                    text TEXT, content_hash TEXT, dim INTEGER, vec BLOB, updated_at TEXT);
                CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED,doc_date UNINDEXED,tokens);
                CREATE TABLE cursors(source_key,source_type,path,last_mtime,last_size,last_line,updated_at);
                INSERT INTO cursors VALUES ('agy:1','agy','',1,2,3,'day');
            """)
            db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,NULL,NULL,?)",
                       (c.mem_id, c.doc_path, c.doc_date, c.section, c.text, c.content_hash, c.doc_date))
            db.execute("INSERT INTO chunks_fts VALUES(?,?,?)", (c.mem_id, c.doc_date, tokenize_for_fts(c.text)))
            db.commit()

    def cli(self, *args, payload=None, rc=0):
        if args[0] == "doctor":
            self.assertEqual(enforce_vault_permissions(self.v)["errors"], [])
        env = dict(PYTHON_ENV, HOME=str(self.home), USERPROFILE=str(self.home), PATH=os.environ["PATH"],
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", *args, "--vault", str(self.v.root)],
                              cwd=self.home, env=env, capture_output=True, text=True,
                              input=json.dumps(payload), timeout=15)
        self.assertEqual(proc.returncode, rc, proc.stderr + proc.stdout)
        return proc.stdout if args[0] == "doctor" else json.loads(proc.stdout)

    def probe(self, name, hook, search, status):
        data = self.cli("hook", "--client", "codex", "--event", "UserPromptSubmit",
                        payload=dict(prompt=Q, session_id=name))
        self.assertEqual("RJ41" in data.get("hookSpecificOutput", {}).get("additionalContext", ""), hook)
        hits = self.cli("search", Q, "--json", "--no-daemon")["hits"]
        self.assertEqual(len(hits), search)
        self.assertTrue(all("RJ41" in h["fact"] for h in hits))
        report = self.cli("doctor", "--no-daemon", "--codex-dir", str(self.home / ".codex"))
        self.assertIn(f"[{status}] hook-sources", report)
        self.assertNotIn("RJ41", report)
        self.assertNotIn("55e2d15f", report)
        return report

    def split(self):
        with VaultWriteLock(self.v.write_lock_file):
            return migrate_legacy_single_db(self.v.root)

    def snapshot(self):
        v = self.v
        return {p: p.read_bytes() for p in (v.index_db, v.runtime_db, v.index_rev_file, v.legacy_db, self.file)
                if p.exists()}

    def test_cli_legacy_split_sync_repeat(self):
        v = self.v
        report = self.probe("single", False, 0, "WARN")
        self.assertIn("migrate-db --vault", report)
        self.assertIn("Automatic Hook injection unavailable", report)
        legacy = v.legacy_db.read_bytes()
        first = self.cli("migrate-db")
        self.assertEqual(first["action"], "imported")
        self.assertIn("doctor --vault", first["next"])
        report = self.probe("split", False, 1, "WARN")
        for evidence in ("[PASS] sqlite-index", "mismatch=1", "source_span=1", "sync --vault", "cache-only", "revision"):
            self.assertIn(evidence, report)
        self.assertFalse(self.cli("reconcile", "--no-daemon")["reconciled"])
        self.assertTrue(self.cli("sync", "--no-daemon")["mutated"])
        self.probe("sync", True, 1, "PASS")
        with closing(sqlite3.connect(v.runtime_db)) as db:
            db.execute("UPDATE cursors SET last_line=51")
            db.commit()
        before = self.snapshot()
        repeat = self.cli("migrate-db")
        self.assertEqual((repeat["action"], repeat["chunks"], repeat["index_rev"]), ("preserved", 1, 2))
        self.assertEqual(before, self.snapshot())
        self.assertEqual(v.legacy_db.read_bytes(), legacy)
        self.probe("repeat", True, 1, "PASS")
        wal = Path(str(v.index_db) + "-wal")
        self.assertFalse(wal.exists() and wal.stat().st_size)

    def test_matching_keys_and_orphan(self):
        with closing(sqlite3.connect(self.v.legacy_db)) as db:
            db.execute("ALTER TABLE chunks ADD COLUMN source_keys TEXT DEFAULT 'agy:55e2d15f'")
        self.split()
        self.probe("key-split", True, 1, "PASS")
        self.file.unlink()
        report = self.probe("missing", False, 0, "WARN")
        self.assertIn("cache_only=1", report)
        before = self.snapshot()
        self.assertEqual(self.split()["chunks"], 1)
        self.assertEqual(self.snapshot(), before)

    def test_zero_length_then_copy_failure_retry(self):
        v = self.v
        v.index_db.touch()
        open_runtime_db(v.runtime_db).close()
        with patch("memcore.storage.migrate_legacy.source_type_from_key", side_effect=ValueError):
            with self.assertRaises(ValueError):
                self.split()
        self.assertFalse(v.index_rev_file.exists())
        self.assertEqual(self.split()["action"], "imported")
        self.assertEqual(self.split()["action"], "preserved")

    def test_published_pair_without_receipts(self):
        v = self.v
        open_runtime_db(v.runtime_db).close()
        sync_index_db(v, use_daemon=False, ssot_rev=0)
        before = self.snapshot()
        self.assertEqual(self.split()["action"], "preserved")
        self.assertEqual(self.snapshot(), before)
        v.index_rev_file.unlink()
        self.blocked()

    def test_corrupt_index_and_incomplete_fts(self):
        self.split()
        with closing(sqlite3.connect(self.v.index_db)) as db:
            db.execute("DELETE FROM chunks_fts")
            db.commit()
        self.blocked()
        self.v.index_db.write_bytes(b"broken")
        self.blocked()

    def test_retry_after_both_commits(self):
        with patch("memcore.storage.migrate_legacy.write_index_rev", side_effect=OSError):
            with self.assertRaises(OSError):
                self.split()
        before = self.snapshot()
        self.assertEqual(self.split()["action"], "recovered_sentinel")
        after = self.snapshot()
        self.assertEqual(after.pop(self.v.index_rev_file), b"00000001")
        self.assertEqual(after, before)

    def test_unpublished_and_published_empty(self):
        v = self.v
        with closing(sqlite3.connect(v.index_db)) as db:
            ensure_index_schema(db)
        self.assertEqual(self.split()["chunks"], 1)
        self.file.unlink()
        sync_index_db(v, use_daemon=False)
        before = self.snapshot()
        self.assertEqual(self.split()["chunks"], 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(check_hook_sources(v)[0], "PASS")
        self.file.write_text(BODY, encoding="utf-8")
        self.assertIn("missing_active=1", check_hook_sources(v)[1])

    def test_invalid_status_and_metadata(self):
        self.file.write_text(BODY.strip() + " <!-- mem:id=abc status=active -->", encoding="utf-8")
        sync_index_db(self.v, use_daemon=False)
        text = self.file.read_text(encoding="utf-8")
        for replacement in ("unknown", "retracted", "expired", "active status=active", "active ent=y"):
            with self.subTest(replacement=replacement):
                self.file.write_text(text.replace("active", replacement), encoding="utf-8")
                self.assertEqual(check_hook_sources(self.v)[0], "WARN")
        self.file.write_bytes(b"\xff")
        self.assertIn("[WARN] hook-sources", self.cli("doctor", "--no-daemon"))

    def blocked(self):
        before = self.snapshot()
        data = self.cli("migrate-db", rc=1)
        self.assertEqual(data["action"], "blocked")
        self.assertNotIn("RJ41", str(data))
        self.assertEqual(self.snapshot(), before)

    def test_pending_drift_partial_corrupt(self):
        v = self.v
        manifest(v).write_text("{}")
        self.blocked()
        manifest(v).unlink()
        self.split()
        v.ssot_rev_file.write_text("2")
        self.blocked()
        v.ssot_rev_file.write_text("0")
        v.index_rev_file.write_bytes(b"00000009")
        self.blocked()
        v.index_rev_file.write_bytes(b"00000001")
        v.runtime_db.unlink()
        self.blocked()
        v.runtime_db.write_bytes(b"broken")
        self.blocked()

    def test_runtime_only_or_unknown_index(self):
        v = self.v
        with closing(open_runtime_db(v.runtime_db)) as db:
            db.execute("INSERT INTO meta VALUES ('progress','saved')")
            db.commit()
        self.blocked()
        with closing(sqlite3.connect(v.index_db)) as db:
            db.execute("CREATE TABLE unrelated(x)")
        self.blocked()

    def test_interrupted_between_commits_is_not_success(self):
        with patch("memcore.storage.migrate_legacy.checkpoint_truncate", side_effect=OSError):
            with self.assertRaises(OSError):
                self.split()
        with self.assertRaises(UnsafeSplit):
            self.split()
        self.blocked()
        self.assertFalse(self.v.index_rev_file.exists())
