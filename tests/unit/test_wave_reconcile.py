import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.ingest.extractor import MemoryCandidate
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.reconciler import (ReconcileDecision, ReconcileFailClosedError,
                                       prepare_reconcile_writes)
from memcore.ingest.slicer import Turn
from memcore.ops.rebuild import rebuild_vault
from memcore.providers.llm import ScriptedLLMProvider
from memcore.retrieval.pipeline import retrieve_v4
from memcore.state.entities import EntityRegistry, EntitySpec
from memcore.storage.locks import FileDriftError, VaultWriteLock


def day(ago=0):
    return (datetime.now(SHANGHAI_TZ).date() - timedelta(days=ago)).isoformat()


def adjudicate(messages):
    ids = re.findall(r"mem_id=([\w-]+)", messages[-1]["content"])
    assert 1 <= len(ids) <= 3
    return json.dumps(dict(action="SUPERSEDE", old_mem_id=ids[0], reason="用户明确更新默认值"))


class WaveReconcile(unittest.TestCase):
    def setUp(self):
        self.fresh()

    def fresh(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.seq = 0

    def batch(self, values, ago=0, scope=(), kind="hard_constraint", handler=adjudicate):
        self.seq += 1
        key = f"agy:source{self.seq}"
        turns, facts = [], []
        for i, value in enumerate(values):
            text = f"默认保存为 {value} 格式文件"
            turns.append(Turn(i + 1, day(ago), "user", text))
            facts.append(dict(section="sample", source_id=key, event_date=day(ago), memory_type=kind,
                              title="报告保存格式", fact=text, entity_ids=list(scope),
                              evidence_spans=[dict(turn_idx=i, quote=text)]))
        ext = ScriptedLLMProvider([json.dumps(dict(memory_candidates=facts, working_ops=[]))])
        nli = ScriptedLLMProvider(['{"verdict":"ENTAILED"}'] * len(facts))
        self.model = ScriptedLLMProvider(handler=handler)
        result = run_ingest_batch(self.v, [RawSessionInput(key, turns)], ext, nli, self.model, today=day())
        self.assertEqual(result["accepted"], len(values))
        return [d[0] for d in result["decisions"]]

    def rows(self, sql="select fact from chunks where status='active'", runtime=False):
        with closing(sqlite3.connect(self.v.runtime_db if runtime else self.v.index_db)) as db:
            return db.execute(sql).fetchall()

    def test_literal_and_decision_window(self):
        for ago in (89, 90, 91):
            for kind in ("hard_constraint", "project_decision", "fact"):
                with self.subTest(ago=ago, kind=kind):
                    self.fresh()
                    scope = ["ent_alpha"] if kind == "fact" else []
                    self.assertEqual(self.batch(["PDF"], ago, scope, kind), ["ADD"])
                    self.assertEqual(self.batch(["DOC"], 0, scope, kind), ["SUPERSEDE"])
                    self.assertEqual(self.rows(), [("默认保存为 DOC 格式文件",)])
                    self.assertEqual(self.batch(["DOC"], 0, scope, kind), ["NOOP"])
                    self.assertFalse(self.model.calls)

    def test_units_paths_and_two_in_batch(self):
        for pair in (["PDF", "DOC"], ["10 MB", "10 GB"], ["/Work/A", "/work/A"]):
            with self.subTest(pair=pair):
                self.fresh()
                self.assertEqual(self.batch(pair), ["ADD", "SUPERSEDE"])
                self.assertEqual(len(self.model.calls), 1)
                self.assertEqual(self.rows(), [(f"默认保存为 {pair[1]} 格式文件",)])

    def test_new_file_chain_recall_and_rebuild(self):
        self.assertEqual(self.batch(["PDF", "DOC", "TXT"]), ["ADD", "SUPERSEDE", "SUPERSEDE"])
        query = "我之前规定的报告保存格式是什么"
        for rebuild in (False, True):
            if rebuild:
                self.v.index_db.unlink()
                rebuild_vault(self.v, use_daemon=False)
            links = dict(self.rows("select mem_id,superseded_by from chunks"))
            self.assertEqual(len(links), 3)
            end, = (k for k, v in links.items() if not v)
            start, = set(links) - set(links.values())
            self.assertEqual(links[links[start]], end)
            self.assertEqual(self.rows("select mem_id from chunks_fts"), [(end,)])
            hits = retrieve_v4(query, self.v.root, use_daemon=False, env={})["hits"]
            self.assertEqual([h["mem_id"] for h in hits], [end])
            self.assertIn("TXT", hits[0]["fact"])
            stale = dict(hits[0], mem_id=start, fact="默认保存为 PDF 格式文件")
            with patch("memcore.retrieval.pipeline.retrieve_via_daemon",
                       return_value={"candidates": [stale] + hits}):
                hybrid = retrieve_v4(query, self.v.root, env={})["hits"]
                self.assertEqual([h["mem_id"] for h in hybrid], [end])

    def test_scope_isolation(self):
        self.batch(["PDF"], 3)
        self.assertEqual(self.batch(["DOC"], 2, ["ent_alpha"]), ["ADD"])
        self.assertEqual(self.batch(["DOC"], 2, ["ent_beta"]), ["ADD"])
        self.assertEqual(self.batch(["TXT"], 1, ["ent_alpha"]), ["SUPERSEDE"])
        self.assertEqual(len(self.rows()), 3)
        reg = EntityRegistry([EntitySpec("ent_" + x, x, (x,), (), ()) for x in ("alpha", "beta")])
        query = "我之前规定的 beta 报告保存格式是什么"
        hits = retrieve_v4(query, self.v.root, registry=reg, use_daemon=False,
                           sliding_entities=["ent_alpha"], env={})["hits"]
        self.assertTrue(any("DOC" in h["fact"] for h in hits))
        self.assertFalse(any("TXT" in h["fact"] for h in hits))

    def test_late_ambiguous_and_unjustified(self):
        self.batch(["DOC"], 2)
        for ago in (4, 2):
            self.assertEqual(self.batch(["PDF"], ago), ["CONFLICT_FLAG"])
        self.assertEqual(self.batch(["TXT"], handler=lambda _: '{"action":"NOOP"}'), ["CONFLICT_FLAG"])
        self.assertEqual(self.rows(), [("默认保存为 DOC 格式文件",)])
        self.assertIn("PDF", self.v.profile_md.read_text())

    def test_guards_new_file_and_revision(self):
        for revision in (False, True):
            self.fresh()
            self.batch(["PDF"], 2)
            path = self.v.ssot_rev_file if revision else self.v.observations_dir / (day() + ".md")

            def drift(messages):
                with VaultWriteLock(self.v.write_lock_file, timeout=0.1):
                    path.write_text("77" if revision else "# 人工新增")
                return adjudicate(messages)

            with self.assertRaises(FileDriftError):
                self.batch(["DOC"], handler=drift)
            with VaultWriteLock(self.v.write_lock_file, timeout=0.1):
                self.assertEqual(path.read_text(), "77" if revision else "# 人工新增")
            self.assertEqual(self.rows("select count(*) from cursors", True), [(1,)])
            self.assertEqual(self.rows(), [("默认保存为 PDF 格式文件",)])

    def test_invalid_targets_and_broken_index_abort(self):
        self.batch(["PDF"], 2)
        mid = self.rows("select mem_id from chunks")[0][0]
        c = MemoryCandidate("sample", "agy:b", "", day(), "fact", "格式", "DOC")
        for old, new in [(mid, mid), ("missing", ""), ("", "")]:
            with self.assertRaises(ValueError):
                prepare_reconcile_writes([ReconcileDecision("SUPERSEDE", c, old, "更新", new)], self.v)
        with closing(sqlite3.connect(self.v.index_db)) as db:
            db.execute("alter table chunks rename to broken")
        with self.assertRaises(ReconcileFailClosedError):
            self.batch(["DOC"])
        self.assertEqual(self.rows("select count(*) from cursors", True), [(1,)])
