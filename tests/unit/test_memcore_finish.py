import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import test_wave_ingest as ingest
import test_wave_reconcile as reconcile
from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn
from memcore.providers.llm import ScriptedLLMProvider
from memcore.retrieval import pipeline
from memcore.retrieval.bm25_fallback import topic_evidence
from memcore.retrieval.postprocess import _clip_fact
from memcore.retrieval.tokenizer import tokenize_for_fts
from memcore.storage.index_db import sync_index_db
from test_wave_retrieval import BENCH, UNKNOWN


class Finish(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_semantic_hit_without_topic_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            v = VaultPaths.from_dir(tmp)
            v.state_dir.mkdir()
            v.observations_dir.mkdir()
            shutil.copy(BENCH / "demo_vault/state/entities.json", v.state_dir)
            fact = "ChronosKV 采用 WAL 预写日志实现故障恢复"
            (v.observations_dir / "2030-01-01.md").write_text(
                f"## 今日样本\n1. {fact} <!-- mem:id=wal type=project_decision ent=ent_chronoskv -->\n")
            sync_index_db(v, use_daemon=False)
            with closing(sqlite3.connect(v.index_db)) as db, db:
                db.execute("update chunks set vec=zeroblob(4),dim=1 where mem_id='wal'")
            query = "ChronosKV 怎么扛住突然断电？"
            reg = pipeline.load_entity_registry(v)
            ctx = pipeline.build_policy_context(query, registry=reg)
            terms, overview = topic_evidence(query, ctx, reg)
            self.assertFalse(overview)
            self.assertTrue(terms and terms.isdisjoint(tokenize_for_fts(fact).split()))
            self.assertFalse(pipeline.retrieve_v4(query, tmp, use_daemon=False, env={})["hits"])
            hit = dict(mem_id="wal", doc_date="2030-01-01", section="样本", fact=fact,
                       title="", text=fact, inference="", entity_ids=["ent_chronoskv"],
                       memory_type="project_decision", vec_sim=0.82, fused=0.84)
            with patch.object(pipeline, "retrieve_via_daemon", return_value={"candidates": [hit]}):
                hits = pipeline.retrieve_v4(query, tmp, env={})["hits"]
                self.assertIn("wal", [h["mem_id"] for h in hits])
                hit["vec_sim"] = 0.20
                for q in UNKNOWN:
                    self.assertFalse(pipeline.retrieve_v4(q, tmp, env={})["hits"])

    def test_equivalent_noop_does_not_create_proposal(self):
        t = self.fixture(reconcile.WaveReconcile)
        t.v.profile_md.write_text("# 画像\n")
        judge = ScriptedLLMProvider(['{"action":"NOOP","reason":"同义复述"}'])
        for i, verb in enumerate(("用 WAL 预写日志保证", "通过 WAL 预写日志确保")):
            text = f"ChronosKV {verb}断电不丢数据"
            key = f"agy:wal{i}"
            day = reconcile.day(1 - i)
            fact = dict(section="sample", title="日志保障", fact=text, event_date=day,
                        source_id=key, memory_type="project_decision",
                        evidence_spans=[dict(turn_idx=0, quote=text)])
            model = ScriptedLLMProvider([json.dumps(dict(memory_candidates=[fact], working_ops=[]))])
            nli = ScriptedLLMProvider(['{"verdict":"ENTAILED"}'])
            result = run_ingest_batch(t.v, [RawSessionInput(key, [Turn(1, day, "user", text)])],
                                      model, nli, judge, today=day)
            self.assertEqual(result["decisions"][0][0], ("ADD", "NOOP")[i])
        self.assertEqual(len(judge.calls), 1)
        self.assertEqual(t.v.profile_md.read_text(), "# 画像\n")
        self.assertEqual(len(t.rows()), 1)

    def test_noop_does_not_hide_literal_changes(self):
        for old, new in (("PDF", "DOC"), ("10 MB", "10 GB"), ("/Work/A", "/work/A"),
                         ("a.pdf", "a.doc"), ("允许", "不允许"), ("10", "20")):
            with self.subTest(old=old, new=new):
                t = self.fixture(reconcile.WaveReconcile)
                t.batch([old], 1)
                result = t.batch([new], handler=lambda _: '{"action":"NOOP"}')
                self.assertEqual(result, ["CONFLICT_FLAG"])
                self.assertIn(new, t.v.profile_md.read_text())
                self.assertEqual(t.rows(), [(f"默认保存为 {old} 格式文件",)])

    def test_distinct_working_targets(self):
        t = self.fixture(ingest.WaveIngest)
        text = "发布任务已完成，发布任务文档还没做"
        doc = dict(op="upsert", section="mainlines", topic="发布任务文档",
                   summary="文档还没做", **ingest.evidence(text))
        t.ingest(text, [ingest.resolve(text), doc], judge=ScriptedLLMProvider([ingest.YES] * 2))
        self.assertIn("等待发布", t.archive.read_text())
        self.assertIn("文档还没做", t.v.working_md.read_text())
        self.assertFalse(t.rows("select * from hallucination_rejects"))

    def test_rejected_savings_does_not_block_resolution(self):
        t = self.fixture(ingest.WaveIngest)
        text = "发布任务完成了"
        fact = dict(title="发布任务", fact="发布任务节省了 500 元", section="sample",
                    memory_type="fact", event_date=ingest.DAY, **ingest.evidence(text))
        t.ingest(text, [ingest.resolve(text)], facts=[fact])
        self.assertIn("等待发布", t.archive.read_text())
        self.assertNotIn("等待发布", t.v.working_md.read_text())
        self.assertEqual(t.rows("select stage from hallucination_rejects"), [("gate2_date_num",)])

    def test_same_target_opposite_states_are_blocked(self):
        t = self.fixture(ingest.WaveIngest)
        text = "发布任务已完成"
        fact = dict(title="发布任务", fact="发布任务未完成", section="sample",
                    memory_type="fact", event_date=ingest.DAY, **ingest.evidence(text))
        t.ingest(text, [ingest.resolve(text)], facts=[fact],
                 judge=ScriptedLLMProvider(['{"verdict":"ENTAILED"}', ingest.YES]))
        self.assertFalse(t.archive.exists())
        self.assertIn("等待发布", t.v.working_md.read_text())
        self.assertEqual(t.rows("select count(*) from hallucination_rejects where stage='consistency'"), [(2,)])

    def test_date_only_in_middle(self):
        clipped = _clip_fact("甲" * 180 + "2026-12-30" + "乙" * 180, 80)
        self.assertIn("2026-12-30", clipped)
        self.assertLessEqual(len(clipped), 80)

    def test_hook_import_defers_event_dependencies(self):
        code = "import memcore.cli, memcore.hooks.cli, sys; print(*sys.modules)"
        names = subprocess.check_output([sys.executable, "-B", "-c", code], text=True).split()
        for suffix in ("state.context_renderer", "adapters", "retrieval.pipeline", "retrieval.recall_core",
                       "ingest.redact", "storage.crash_protocol"):
            self.assertNotIn("memcore." + suffix, names)

    def test_hook_sqlite_uri_escapes_reserved_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            # '?' is illegal in Windows NTFS filenames; keep '#', '=', '%2F', spaces & CJK everywhere.
            fname = "中文 #mode=rw%2F.sqlite" if os.name == "nt" else "中文 #?mode=rw%2F.sqlite"
            path = VaultPaths.from_dir(tmp).root / fname
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("create table marker(value)")
                db.execute("insert into marker values (42)")
            for immutable in (True, False):
                with closing(connect_sqlite_ro(path, immutable=immutable)) as db:
                    self.assertEqual(db.execute("select value from marker").fetchone(), (42,))
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("delete from marker")

    def test_conflicting_working_ops_same_id(self):
        t = self.fixture(ingest.WaveIngest)
        text = "发布任务完成了"
        change = dict(op="upsert", item_id="a", topic="发布任务", section="mainlines",
                      summary="发布任务进行中", **ingest.evidence(text))
        t.ingest(text, [ingest.resolve(text), change], judge=ScriptedLLMProvider([ingest.YES] * 2))
        self.assertFalse(t.archive.exists())
        self.assertIn("等待发布", t.v.working_md.read_text())
        self.assertEqual(t.rows("select count(*) from hallucination_rejects where stage='consistency'"), [(2,)])

    def test_same_target_compatible_updates_survive(self):
        t = self.fixture(ingest.WaveIngest)
        text = "发布任务进行中，置顶发布任务"
        update = dict(op="upsert", item_id="a", topic="发布任务", section="mainlines",
                      summary="发布任务进行中", **ingest.evidence(text))
        t.ingest(text, [update, dict(update, pinned=True)], judge=ScriptedLLMProvider([ingest.YES] * 2))
        item = next(i for i in json.loads(t.w.read_text())["items"] if i["item_id"] == "a")
        self.assertTrue(item["pinned"])
        self.assertEqual(item["summary"], "发布任务进行中")
        self.assertFalse(t.rows("select * from hallucination_rejects"))
