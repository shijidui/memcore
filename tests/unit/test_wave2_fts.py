import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.retrieval import pipeline as p
from memcore.storage.index_db import sync_index_db

QUERY = "写入日志如何保证断电恢复"
WORKSPACE = ["/work/alpha"]


def fixture(v):
    v.state_dir.mkdir()
    v.observations_dir.mkdir()
    registry = dict(entities=[dict(entity_id="ent_alpha", aliases=["AlphaVault"],
                                   workspace_globs=WORKSPACE)])
    (v.state_dir / "entities.json").write_text(json.dumps(registry))
    lines = ["## 今日样本"]
    for i in range(1, 31):
        lines.append(f"{i}. 恢复 断电 保证 如何 日志 写入 志如 证断 电恢 何保 入日 "
                     f"<!-- mem:id=other{i} type=project_decision ent=ent_beta -->")
    lines.append(f"31. **{QUERY}。** 必须先将 WAL 预写日志同步到磁盘，重启后按序重放完整记录。 "
                 "<!-- mem:id=correct type=project_decision ent=ent_alpha -->")
    (v.observations_dir / "2026-12-22.md").write_text("\n".join(lines) + "\n")


class FtsScope(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        fixture(self.v)
        sync_index_db(self.v, use_daemon=False)

    def test_31st_answer_in_fallback_and_hybrid(self):
        reg = p.load_entity_registry(self.v)
        ctx = p.build_policy_context(QUERY, registry=reg, workspace_paths=WORKSPACE)
        self.assertFalse(ctx.has_personal_or_decision)
        self.assertEqual(ctx.cwd_entities, ("ent_alpha",))
        tokens = p.select_query_tokens(QUERY, max_tokens=32)
        with closing(p.open_index_ro(self.v.index_db)) as db:
            raw = p.local_bm25_query(db, tokens, limit=31)
            self.assertEqual(len(raw), 31)
            self.assertEqual(list(raw)[30], "correct")
            self.assertTrue(all(k.startswith("other") for k in list(raw)[:30]))
        for hybrid in (False, True):
            with self.subTest(hybrid=hybrid), patch.object(p, "retrieve_via_daemon",
                                                          return_value={"candidates": []}) as rpc:
                result = p.retrieve_v4(QUERY, self.v.root, WORKSPACE, use_daemon=hybrid, env={})
                if hybrid:
                    scores = rpc.call_args.kwargs["bm25_scores"]
                    self.assertIn("correct", scores)
                    self.assertEqual(tuple(rpc.call_args.kwargs["policy_ctx"]["refilled_ids"]), ("correct",))
                    self.assertLessEqual(len(scores), 30)
                self.assertEqual([h["mem_id"] for h in result["hits"]], ["correct"])

    def test_two_connections_with_cross_project_noise(self):
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            block = p.run_session_hook_recall_v4("test:fts", QUERY, WORKSPACE, profile_dir=self.v.root,
                                                 use_daemon=False, env={})
            self.assertIn("WAL", block)
            self.assertLessEqual(connect.call_count, 2)

    def test_refilled_vector_survives_foreign_background(self):
        import numpy as np
        from memcore.retrieval.daemon import _parse_policy_ctx
        from memcore.retrieval.daemon_retrieve import run_daemon_retrieve

        meta = []
        for i in range(31):
            own = i == 30
            meta.append(dict(mem_id="correct" if own else f"other{i+1}", title="", fact=QUERY,
                             memory_type="project_decision", entity_ids=["ent_alpha" if own else "ent_beta"],
                             section="样本", inference="", doc_date="2026-12-22",
                             searchable_text=QUERY, display_text=QUERY))
        idx = {c["mem_id"]: i for i, c in enumerate(meta)}
        vals = [0.87] * 30 + [0.83]
        matrix = np.asarray([[v, (1-v*v)**0.5] for v in vals], dtype=np.float32)
        ctx = _parse_policy_ctx(dict(cwd_entities=["ent_alpha"], matched_entities=["ent_alpha"],
                                     refilled_ids=["correct"]))

        def candidates(score):
            result = run_daemon_retrieve(matrix, meta, idx, QUERY, np.array([1., 0.], dtype=np.float32),
                                         {"correct": score}, ctx)
            return [h["mem_id"] for h in result["candidates"]]

        self.assertEqual(candidates((0.85, 11)), ["correct"])
        self.assertEqual(candidates((0.05, 1)), [])
