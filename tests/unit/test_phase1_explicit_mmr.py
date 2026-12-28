"""Phase 1C/1D policy, evidence, transport and diversity regressions."""
import json
import tempfile
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import numpy as np

from memcore.config import VaultPaths
from memcore.mcp import views
from memcore.retrieval import client, pipeline
from memcore.retrieval.bm25_fallback import fallback_bm25_policy
from memcore.retrieval.daemon import _parse_policy_ctx
from memcore.retrieval.daemon_admission import classify_explicit_candidate as classify
from memcore.retrieval.daemon_index import CacheSnapshot, build_allowed_mask
from memcore.retrieval.daemon_retrieve import run_daemon_retrieve
from memcore.retrieval.policy import build_policy_context, evaluate_candidate_policy, resolve_scope
from memcore.retrieval.visibility import in_scope
from memcore.storage.index_db import sync_index_db


def line(mid, text, entity="ent_alpha", kind="project_decision", suffix=""):
    return f"1. {text} <!-- mem:id={mid} type={kind} ent={entity} {suffix} -->\n"


class ExplicitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.day = self.v.observations_dir / "2026-12-20.md"
        entities = [dict(entity_id=f"ent_{key}", aliases=[key + "store"], workspace_globs=["*/" + key])
                    for key in ("alpha", "beta")]
        (self.v.state_dir / "entities.json").write_text(json.dumps(dict(entities=entities)))
        self.reg = pipeline.load_entity_registry(self.v)

    def sync(self, lines):
        self.day.write_text("## 今日样本\n" + lines, encoding="utf-8")
        sync_index_db(self.v, use_daemon=False)

    def ask(self, query, online=False, **kwargs):
        return pipeline.retrieve_v4(query, self.v.root, ["/work/alpha"], use_daemon=online,
                                    retrieval_mode="explicit", **kwargs)

    def context(self, query, cwd="/work/alpha"):
        return build_policy_context(query, self.reg, [cwd], ["ent_beta"], retrieval_mode="explicit")

    def test_scope_mask(self):
        rows = [dict(memory_type=kind, entity_ids=ids, mem_id=str(i) + kind)
                for kind in ("hard_constraint", "project_decision", "fact", "legacy_untyped", "emotional_pulse")
                for i, ids in enumerate([[], ["ent_alpha"], ["ent_beta"], ["ent_beta", "ent_alpha"]])]
        snapshot = CacheSnapshot.build(np.ones((len(rows), 2)), rows)
        excluded = {"2project_decision", "0fact"}
        for query, cwd, expected in [
            ("我之前选的", "/work/alpha", {"ent_alpha"}), ("my project", "/work/alpha", {"ent_alpha"}),
            ("betastore", "/work/alpha", {"ent_beta"}), ("unknown", "/work/unknown", set()),
        ]:
            ctx = self.context(query, cwd)
            self.assertEqual(ctx.cwd_unmatched, not expected)
            self.assertEqual(resolve_scope(ctx), expected)
            mask, pruned = build_allowed_mask(snapshot, ctx, exclude_ids=excluded)
            visible = in_scope(rows, ctx)
            scalar = [r["mem_id"] not in excluded and evaluate_candidate_policy(
                r["memory_type"], r["entity_ids"], "2020-01-01", ctx).allowed for r in rows]
            self.assertEqual(mask.tolist(), scalar)
            self.assertEqual(scalar, [r in visible and r["mem_id"] not in excluded for r in rows])
            self.assertEqual(pruned, len(rows) - len(excluded) - sum(scalar))
            self.assertEqual(len(visible), len(rows) - (2 if expected else 0))
        self.assertFalse(ctx.has_personal_or_decision)
        hook = build_policy_context("我之前选的", self.reg, ["/work/alpha"])
        self.assertFalse(resolve_scope(hook))

    def test_blank_workspace(self):
        for cwd in ("", "  "):
            self.assertFalse(self.context("unknown", cwd).cwd_unmatched)
        self.assertTrue(self.context("unknown", "/unregistered").cwd_unmatched)

    def test_layer_zero(self):
        for q in ("ok", "x", "git status", "Traceback (most recent call last)", "how to use sqlite"):
            self.assertEqual(self.ask(q)["mode"], "no_db")
        self.assertEqual(self.ask(" ")["skip_reason"], "empty")
        self.assertEqual(self.ask("#私密 test")["skip_reason"], "privacy")

    def test_four_routes(self):
        q = "cache flush journal"
        self.sync(line("new", q) + line("foreign", q, "ent_beta", "hard_constraint")
                  + line("old", "legacy buffered storage", suffix="status=superseded by=new"))
        offline, = self.ask(q)["hits"]
        self.assertEqual((offline["mem_id"], offline["evidence_tier"]), ("new", "anchor"))
        meta = [dict(offline, searchable_text=q, display_text=offline["text"])]
        matrix = np.array([[0.5, 0.5]])
        ctx = self.context(q)
        result = run_daemon_retrieve(matrix, meta, {"new": 0}, q, np.array([1., 0.]),
                                     {"new": (offline["raw_bm25_norm"], 3)}, ctx)
        self.assertEqual(result["candidates"][0]["evidence_tier"], "anchor")
        with patch.object(pipeline, "retrieve_via_daemon", return_value=result) as rpc:
            online, = self.ask(q, True)["hits"]
            self.assertEqual(online["vec_sim"], 0.5)
            rpc.return_value = {"candidates": []}
            missing, = self.ask(q, True)["hits"]
            self.assertEqual(missing["vec_sim"], 0)
            replacement, = self.ask("legacy buffered storage", True)["hits"]
            self.assertEqual(replacement["evidence_tier"], "replacement")
            for item in (online, missing, replacement):
                self.assertEqual(item["mem_id"], offline["mem_id"])
            self.assertFalse(self.ask("弃用 legacy billing", True)["hits"])
            self.assertFalse(self.ask("被替代的收款字段", True)["hits"])
            self.assertFalse(self.ask("legacy buffered storage", True, exclude_ids={"new"})["hits"])
        self.sync(line("new", q, "ent_beta") + line("old", "legacy buffered storage",
                                                   suffix="status=superseded by=new"))
        self.assertFalse(self.ask("legacy buffered storage")["hits"])

    def test_raw_evidence_and_final_anchor(self):
        for hits, norm, z, sim, tier in [
            (1, .48, 0, 0, "anchor"), (2, .35, 0, 0, "anchor"), (2, .24, 0, 0, "support"),
            (1, 0, 1.4, .42, "anchor"), (0, 0, 1.4, .50, "anchor"),
            (0, 0, 1.4, .42, "support"), (0, 0, .8, .56, "anchor"), (0, 0, 1., .36, "support"),
            (1, 0, .75, .38, "support"), (1, .47, 0, 0, "none"),
        ]:
            self.assertEqual(classify(hits, norm, z, sim), tier)
        self.assertEqual(classify(rr_p=.25), "anchor")
        self.assertEqual(classify(explicit_query_ent_hit=True, vsim=.42), "anchor")
        self.sync(line("a", "cache flush checkpoint replay") + line("b", "journal flush write"))
        query = "alphastore cache flush"
        with closing(pipeline.open_index_ro(self.v.index_db)) as db:
            rows, _, _ = fallback_bm25_policy(db, {"a": (.01, 1)}, self.context(query), self.reg, set(), query=query)
            self.assertGreater(rows[0]["bm25_norm"], rows[0]["raw_bm25_norm"])
            self.assertEqual(rows[0]["raw_bm25_hits"], 1)
            empty, _, _ = fallback_bm25_policy(db, {}, self.context(query), self.reg, set(), query=query)
            self.assertEqual(empty, [])
        long_q = "cache flush checkpoint replay"
        with patch.object(pipeline, "scoped_bm25_query", return_value=({"b": (.24, 1)}, ())):
            self.assertFalse(self.ask(long_q)["hits"])
        with patch.object(pipeline, "scoped_bm25_query", return_value=({"a": (.5, 2), "b": (.24, 1)}, ())):
            result = self.ask(long_q)
        self.assertEqual([h["evidence_tier"] for h in result["hits"]], ["anchor", "support"])
        with patch.object(views, "retrieve_v4", return_value=result):
            data = views.search(self.v, long_q, include_trace=True)
            self.assertEqual(len(data["hits"]), 2)
            self.assertNotIn("evidence_tier", str(data))
            self.assertNotIn("raw_bm25", str(data))
            self.day.write_text("## 今日样本\n" + line("a", "changed") + line("b", "journal flush write"))
            self.assertFalse(views.search(self.v, long_q)["hits"])

    def test_refill_rpc_and_old_daemon(self):
        q = "cache flush journal"
        self.sync("".join(line(f"other{i}", q, "ent_beta") for i in range(60))
                  + line("match", q + " " + "more " * 50))
        with patch.object(client, "daemon_rpc", return_value={"ok": True, "candidates": [{"mem_id": "wrong"}]}) as rpc:
            result = self.ask(q, True, top_k=10, use_reranker=True)
        self.assertTrue(result["trace"]["daemon_protocol_mismatch"])
        self.assertEqual(result["mode"], "bm25_fallback")
        self.assertEqual([c["mem_id"] for c in result["hits"]], ["match"])
        req = rpc.call_args.args[0]
        self.assertEqual(req["policy_ctx"]["refilled_ids"], ("match",))
        self.assertEqual(list(req["bm25_scores"]), ["match"])
        self.assertEqual([req[k] for k in ("retrieval_mode", "vec_route_k", "coarse_k", "top_rerank",
                                          "min_vec_sim", "refilled_limit")], ["explicit", 60, 30, 20, .30, 60])
        raw = dict(req["policy_ctx"], refilled_ids=list(range(60)))
        ctx = _parse_policy_ctx(raw, req["retrieval_mode"], req["refilled_limit"])
        self.assertEqual(len(ctx.refilled_ids), 60)
        meta = [dict(mem_id=str(i), memory_type="fact", entity_ids=[], doc_date="2026-12-01",
                     searchable_text=q, title="", fact=q, inference="", section="", display_text=q)
                for i in range(70)]
        rr = Mock()
        rr.score.side_effect = lambda query, docs: [.5] * len(docs)
        res = run_daemon_retrieve(np.full((70, 1), .32), meta, {str(i): i for i in range(70)},
                                  q, np.ones(1), {}, ctx, reranker=rr, **{
                                      k: req[k] for k in ("vec_route_k", "coarse_k", "top_rerank", "min_vec_sim")})
        self.assertEqual(res["trace"]["vec_hits"], 60)
        self.assertEqual(len(res["trace"]["policy"]), 30)
        self.assertEqual(len(rr.score.call_args.args[1]), 20)
        self.assertEqual(len(res["candidates"]), 20)


class DiversityTests(unittest.TestCase):
    def test_pair_identity(self):
        from memcore.retrieval.postprocess import apply_mmr
        for a, b, left, right, count in [
            ("East-A100", "East-A101", [], [], 2),
            ("站号 101", "站号 102", [], [], 2),
            ("11月", "12月", [], [], 2),
            ("Nov", "Dec", [], [], 2),
            ("Nov", "11月", [], [], 1),
            ("2025-01-02", "2025-01-03", [], [], 2),
            ("限重 10 kg", "限重 12kg", [], [], 2),
            ("v2", "V2.0", [], [], 1),
            ("v2", "v2.1", [], [], 2),
            ("A10 -5°C", "A10 20箱", ["p"], ["p"], 2),
            ("缓存预写", "预写缓存", ["p"], ["q"], 2),
            ("缓存预写", "预写缓存", ["p", "q"], ["q", "r"], 1),
            ("缓存预写", "预写缓存", [], ["p"], 1),
        ]:
            with self.subTest(a=a, b=b, entities=left):
                pair = [dict(mem_id="a", text=a, entity_ids=left, doc_date="2025-01-01"),
                        dict(mem_id="b", text=b, entity_ids=right, doc_date="2025-12-01")]
                self.assertEqual(len(apply_mmr(pair, {"b|a": .90})), count)

    def test_defer_other_station_until_distinct_evidence_selected(self):
        from memcore.retrieval.postprocess import apply_mmr
        items = [dict(mem_id=mid, text=text, fused=score) for mid, text, score in [
            ("A101", "A101 dispatch", 1.), ("A102", "A102 dispatch", .96),
            ("temp", "temperature", .78), ("copy", "dispatch A102", .93)]]
        sims = {"A101|A102": .98, "A101|copy": .98, "A101|temp": .65,
                "temp|A102": .65, "temp|copy": .65, "A102|copy": .90}
        for k in (2, 3, 4):
            hits = apply_mmr(items, sims, top_k=k)
            self.assertEqual([h["mem_id"] for h in hits], ["A101", "temp", "A102"][:k])
        # A new selection may defer a previously diverse item or invalidate a deferred one.
        sims.update({"A101|A102": .60, "A101|copy": .55, "A102|temp": .99})
        self.assertEqual(apply_mmr(items, sims, top_k=4), items[:3])

    def test_multiple_selected_and_no_vector(self):
        from memcore.retrieval.postprocess import apply_mmr
        items = [dict(mem_id=mid, text="dispatch " + code, fused=score)
                 for mid, code, score in [("a", "A1", 1.), ("b", "B2", .98), ("c", "B2", .91)]]
        sims = {"a|b": .94, "a|c": .99, "b|c": .91}
        self.assertEqual(apply_mmr(items, sims), items[:2])
        for row in items:
            row["fact"], row["text"] = row["text"], "identical fallback tokens"
        self.assertEqual(apply_mmr(items, {}), items[:2])
        items[2]["fact"] = "other"
        self.assertEqual(apply_mmr(items, {"a|b": .98, "a|c": .1}, top_k=2), [items[0], items[2]])

    def test_english_positive_and_mixed(self):
        from memcore.retrieval.tokenizer import has_personal_signal, skip_query_reason
        for q in ("I prefer concise answers", "I decided to use SQLite", "My old setup", "That one is mine",
                  "I chose blue", "I usually use X, how do I migrate?", "I bought this myself",
                  "I plan to travel", "I always work late", "I mentioned tea", "I agreed on this"):
            self.assertTrue(has_personal_signal(q), q)
            self.assertEqual(skip_query_reason(q, env={}), "", q)
        self.assertTrue(build_policy_context("my project").has_personal_or_decision)

    def test_english_negative_and_noise(self):
        from memcore.retrieval.tokenizer import has_personal_signal, skip_query_reason
        for q in ("Help me set up my environment", "Tell me about DNS", "show me my config",
                  "Give me a hint", "teach me recursion", "How do I configure my server?",
                  "How can I format my drive?", "How should I deploy?", "I need help", "mystery"):
            self.assertFalse(has_personal_signal(q), q)
        for q in ("I get a TypeError when running my code", "I got an exception in my app",
                  "I see a traceback", "I hit a bug", "Traceback (most recent call last)\nmy error"):
            self.assertFalse(has_personal_signal(q), q)
            self.assertEqual(skip_query_reason(q, env={}), "code_noise", q)
        self.assertEqual(skip_query_reason("```py\nprint('I prefer my coffee')\n```", env={}), "code_ratio")
