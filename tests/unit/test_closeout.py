"""Synthetic vaults only. Exercise real CLI dispatch, SQLite and nightly finalization."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch

from memcore.cli import main
from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.ops.forget_undo import inspect_forget_impact
from memcore.ops.nightly import run_nightly
from memcore.providers.llm import ScriptedLLMProvider
from memcore.storage.runtime_db import open_runtime_db
from memcore.storage.runtime_schema import prune_old_logs
from test_wave2_short import nightly, row


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in [root, *root.rglob("*")]}


class VaultTest(unittest.TestCase):
    def setUp(self):
        self.v = VaultPaths.from_dir(self.enterContext(tempfile.TemporaryDirectory()))


class ForgetImpact(VaultTest):
    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main([*args, "--vault", str(self.v.root)]), 0)
        return json.loads(out.getvalue())

    def setUp(self):
        super().setUp()
        v = self.v
        v.observations_dir.mkdir()
        v.state_dir.mkdir()
        self.doc = v.observations_dir / "2026-12-21.md"
        self.doc.write_text("""## 今日样本
1. 引用 id=m1 的记录 <!-- mem:id=old status=superseded by=m1 -->
2. **存储引擎** 使用日志 <!-- mem:id=m1 ent=kv src=codex:abc@L9-L9~v1.aaaaaaaaaaaaaaaa.0.0-7 -->
3. 未知来源 <!-- mem:id=no-src -->
4. 另一来源 <!-- mem:id=other src=codex:abcd@L1-L9 -->
5. 已撤回 <!-- mem:id=hidden src=codex:abc@L9-L9 status=retracted -->
""")
        (v.observations_dir / "2026-12-22.md").write_text("""## 观察中
- 其他消息 <!-- mem:id=related --> <!-- src:agy:other@L1-L1,codex:abc@L45-L47 -->
- 新版本 <!-- mem:id=new -->
""")
        (v.state_dir / "working.json").write_text(json.dumps(dict(items=[
            dict(item_id="w1", topic="待办", entity_ids=["kv"]),
            dict(item_id="w2", topic="重写存储"),
            dict(item_id="w3", topic="存储引擎", status="resolved"),
            dict(item_id="w4", topic="待办", entity_ids=["kv2"]),
        ])))
        v.profile_md.write_text("""## 8 规则
- [ ] m1
## 9 待核对
- [ ] 核对 | 引文 m1
- [ ] 调整引擎
- [x] m1
- [ ] m1-other
## 10 其他
- [ ] m1
""")

    def test_impact_cli_is_read_only_and_scoped(self):
        before = snapshot(self.v.root)
        with patch("sqlite3.connect", side_effect=AssertionError("preview opened DB")):
            impact = self.cli("forget", "m1", "--impact-only")
            unknown = inspect_forget_impact(self.v, "no-src")
            with self.assertRaises(KeyError):
                inspect_forget_impact(self.v, "missing")
        self.assertEqual(snapshot(self.v.root), before)
        self.assertEqual(impact["target"], dict(mem_id="m1", doc_path="observations/2026-12-21.md",
                         status="active", source_span="codex:abc@L9-L9~v1.aaaaaaaaaaaaaaaa.0.0-7"))
        self.assertEqual(unknown["target"]["source_span"], "unknown")
        self.assertEqual(unknown["same_source"], [])
        self.assertEqual([c["mem_id"] for c in impact["same_source"]], ["related"])
        refs = impact["possible_references"]
        self.assertEqual([(w["item_id"], w["matched_by"]) for w in refs["working"]],
                         [("w1", ["entity"]), ("w2", ["keyword"])])
        self.assertEqual([(p["line"], p["matched_by"]) for p in refs["profile_proposals"]],
                         [(4, ["mem_id"]), (5, ["keyword"])])

    def test_untitled_file_and_quoted_reason_are_not_fabricated_sources(self):
        doc = self.v.observations_dir / "legacy.md"
        doc.write_text('- 历史记录 <!-- mem:id=legacy status=retracted reason="check src=codex:abc@L1-L1" -->')
        result = inspect_forget_impact(self.v, "legacy")
        self.assertEqual(result["target"]["source_span"], "unknown")
        self.assertEqual(result["same_source"], [])

    def test_direct_chain_both_directions(self):
        self.doc.write_text(self.doc.read_text().replace("id=m1 ent=", "id=m1 status=superseded by=new ent="))
        result = inspect_forget_impact(self.v, "m1")
        self.assertEqual(result["target"]["status"], "superseded")
        chain = result["replacement_chain"]
        self.assertEqual([c["mem_id"] for c in chain["upstream"]], ["old"])
        self.assertEqual([c["mem_id"] for c in chain["downstream"]], ["new"])

    def test_forget_only_target_and_undo(self):
        v = self.v
        protected = [v.profile_md, v.state_dir / "working.json", v.observations_dir / "2026-12-22.md"]
        before = [p.read_bytes() for p in protected]
        original = self.doc.read_text()
        result = self.cli("forget", "m1", "--no-daemon")
        self.assertFalse(result["already_retracted"])
        self.assertEqual(result["mem_id"], "m1")
        self.assertIn("commit", result)
        self.assertEqual(inspect_forget_impact(v, "m1")["target"]["status"], "retracted")
        self.assertEqual([i for i, pair in enumerate(zip(original.splitlines(), self.doc.read_text().splitlines(),
                                                       strict=True)) if pair[0] != pair[1]], [2])
        self.assertEqual([p.read_bytes() for p in protected], before)
        self.assertTrue(self.cli("undo", result["tx_id"], "--no-daemon")["ok"])
        self.assertEqual(self.doc.read_text(), original)
        self.assertEqual([p.read_bytes() for p in protected], before)


class LogRetention(VaultTest):
    def setUp(self):
        super().setUp()
        now = datetime.now(SHANGHAI_TZ)
        with closing(open_runtime_db(self.v.runtime_db)) as db, db:
            for key, age in (("old", 31), ("recent", 29)):
                t = now - timedelta(days=age)
                ts = t.strftime("%Y-%m-%d %H:%M:%S")
                db.execute("INSERT INTO recall_logs(ts,mode,elapsed_ms) VALUES(?,?,1)", (ts, key))
                db.execute("INSERT INTO hook_dedup(conversation_id,last_input_hash,updated_at,topic_anchor) "
                           "VALUES(?,'test',?,?)", (key, t.timestamp(), key))
                db.execute("INSERT INTO hook_errors(ts,error_type) VALUES(?,'test')", (ts,))
                db.execute("INSERT INTO runs(run_at,summary) VALUES(?,?)", (ts, key))
                db.execute("INSERT INTO hallucination_rejects(ts) VALUES(?)", (ts,))
                db.execute("INSERT INTO meta VALUES(?,?)", (key, ts))
                db.execute("INSERT INTO cursors VALUES(?,'codex','',1,1,1,?)", (key, ts))
        self.before = self.rows()

    def rows(self):
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    for table in ("recall_logs", "hook_dedup", "hook_errors", "meta",
                                  "cursors", "runs", "hallucination_rejects")}

    def test_previews_do_not_prune(self):
        before = snapshot(self.v.root)
        with patch("memcore.ops.nightly.prune_old_logs") as prune:
            for flag in ("dry_run", "sample_run"):
                result = run_nightly(self.v.root, sources="", no_commit=True, **{flag: True})
                self.assertEqual(result["status"], flag)
                self.assertEqual(snapshot(self.v.root), before)
            prune.assert_not_called()
        self.assertEqual(self.rows(), self.before)

    def test_nightly_noop_keeps_recent_and_protected_rows(self):
        result = run_nightly(self.v.root, sources="", no_commit=True, use_daemon=False)
        self.assertTrue(result["ok"], result)
        after = self.rows()
        for table in ("hook_errors", "meta", "cursors", "hallucination_rejects"):
            self.assertEqual(after[table], self.before[table])
        self.assertEqual(after["runs"][:-1], self.before["runs"])
        for table in ("recall_logs", "hook_dedup"):
            self.assertEqual(after[table], self.before[table][1:])

    def test_nightly_after_ingest(self):
        path = self.v.root / "trial.jsonl"
        path.write_text(row("取消发布"))
        result = nightly(self.v, path, ScriptedLLMProvider(['{"memory_candidates":[],"working_ops":[]}']))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["batches_run"], 1)
        after = self.rows()
        for table in ("recall_logs", "hook_dedup"):
            self.assertEqual(after[table], self.before[table][1:])
        for table in ("cursors", "runs"):
            self.assertEqual(after[table][:2], self.before[table])

    def test_two_deletes_are_atomic(self):
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            db.execute("CREATE TEMP TRIGGER fail BEFORE DELETE ON hook_dedup "
                       "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                prune_old_logs(db)
            self.assertFalse(db.in_transaction)
        self.assertEqual(self.rows(), self.before)
