import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from memcore.config import VaultPaths
from memcore.ingest.extractor import Stage1FailClosedError
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn, slice_session_turns
from memcore.providers.llm import ScriptedLLMProvider
from memcore.storage.obs_parser import parse_observation_file
from memcore.state.working_sm import WorkingState, WorkingItem, save_working_state


class IngestContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.s = RawSessionInput("agy:b", [Turn(1, "2030-01-01", "user", "已完成测试")])
        self.evidence = dict(source_id="agy:b", evidence_spans=[dict(turn_idx=0, quote="已完成测试")])
        self.c = dict(section="sample", event_date="2030-01-01", memory_type="fact",
                      title="测试", fact="已完成测试", **self.evidence)

    def extract(self, data):
        self.model = ScriptedLLMProvider([json.dumps(data)] * 2)
        nli = ScriptedLLMProvider(['{"verdict":"ENTAILED"}'])
        return run_ingest_batch(self.v, [self.s], self.model, nli_provider=nli, today="2030-01-01")

    def rows(self, sql):
        db = sqlite3.connect(self.v.runtime_db)
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_schema_retry(self):
        for payload in ({}, {"memory_candidates": "error"}, {"memory_candidates": [{}]},
                        {"memory_candidates": [], "working_ops": [None]},
                        {"memory_candidates": [], "working_ops": [], "profile_proposals": {}}):
            with self.assertRaises(Stage1FailClosedError):
                self.extract(payload)
            self.assertEqual(len(self.model.calls), 2)
            self.assertEqual(self.rows("select * from cursors"), [])
            self.assertEqual(self.rows("select status from runs order by id desc limit 1"), [("stage1_fail_closed",)])
        self.extract(dict(memory_candidates=[], working_ops=[]))
        self.assertEqual(self.rows("select last_line from cursors"), [(1,)])

    def test_op_evidence(self):
        w = self.v.state_dir / "working.json"
        save_working_state(w, WorkingState(1, "2030-01-01", [WorkingItem("t", "decisions", "测试", "pending")]))
        op = dict(op="resolve", item_id="t", resolution_note="已完成测试")
        self.extract(dict(memory_candidates=[], working_ops=[op, dict(op="upsert", section="mainlines",
            topic="未知", summary="捏造", **dict(self.evidence, source_id="agy:unknown"))]))
        self.assertEqual([i["item_id"] for i in json.loads(w.read_text())["items"]], ["t"])
        self.assertEqual(self.rows("select count(*) from hallucination_rejects where stage='working_evidence'"), [(2,)])
        self.extract(dict(memory_candidates=[], working_ops=[dict(op, **self.evidence)]))
        self.assertEqual(json.loads(w.read_text())["items"], [])
        self.assertIn("已完成测试", (w.parent / "working_archive.jsonl").read_text())

    def test_multiline_id(self):
        cand = dict(self.c, title="测试\n2. 标题", fact="已完成测试\n- 正文", inference="推断\n2. 另一个推断")
        result = self.extract(dict(memory_candidates=[cand], working_ops=[]))
        chunks = parse_observation_file(self.v.observations_dir / "2030-01-01.md")
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].mem_id, result["created_ids"][0])
        self.assertIn("另一个推断", chunks[0].inference)

    def test_cross_source(self):
        cand = dict(self.c, source_id="agy:a", span_tag="agy:b@L1-L1")
        self.extract(dict(memory_candidates=[cand], working_ops=[]))
        self.assertEqual(self.rows("select reason from hallucination_rejects"), [("source_span_mismatch",)])
        self.assertFalse(list(self.v.observations_dir.glob("*.md")))

    def test_slice_budget(self):
        turns = [Turn(i, "2030-01-01", "user", "甲"*700) for i in range(1, 68)]
        turns.append(Turn(68, "2030-01-01", "user", "乙"*50000))
        slices = slice_session_turns("agy:b", turns, max_chars=24000)
        self.assertEqual(turns, [t for s in slices for t in s.turns])
        for i, s in enumerate(slices):
            p = self.v.root / f"{i}.txt"
            p.write_text(s.formatted_text)
            self.assertLessEqual(len(p.read_text()), 24000)
        self.assertTrue(slices[-1].formatted_text.endswith("…"))
