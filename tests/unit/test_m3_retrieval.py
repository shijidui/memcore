"""M3 First-Principles Signal P, Pre-RRF 2D Policy, Bayesian Z-Score, Top-6 Rerank & Config Tests."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from test_layout import PYTHON_ENV, HOME_PATH

REPO_ROOT = Path(__file__).resolve().parents[2]

from memcore.config import VaultPaths
from memcore.retrieval.explain import run_explain
from memcore.retrieval.pipeline import retrieve_v4, run_session_hook_recall_v4
from memcore.retrieval.policy import (
    build_policy_context,
    evaluate_candidate_policy,
    has_personal_or_decision_intent,
    type_recency_decay,
)
from memcore.retrieval.postprocess import (
    apply_mmr,
    format_hit_preserving_inference,
    parse_injected_window,
    parse_sliding_entities,
    update_injected_window,
    update_sliding_entities,
)
from memcore.retrieval.tokenizer import (
    extract_tech_tokens,
    select_query_tokens,
    tokenize_for_fts,
)
from memcore.state.entities import EntityRegistry
from memcore.storage.index_db import sync_index_db

DEMO_VAULT = REPO_ROOT / "tests" / "benchmarks" / "demo_vault"
BENCH_FILE = REPO_ROOT / "tests" / "benchmarks" / "retrieval_bench.json"


class M3RetrievalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = EntityRegistry.from_file(DEMO_VAULT / "state" / "entities.json")

    def test_first_principles_signal_p_and_tech_tokenization(self) -> None:
        # Generic tech, polite/negated imperatives & pedagogical how-to MUST be P=False
        for neg in (
            "动态规划记忆化搜索怎么剪枝",
            "TCP 要不要开 Nagle",
            "B 树和 B+ 树的取舍",
            "PEP8 代码风格规范",
            "比特币钱包冷存储方案",
            "帮我用 Python 写归并排序",
            "别帮我删文件",
            "不要给我自动格式化代码",
            "帮我写一下区间动态规划的状态转移方程",
            "我平时怎么理解虚拟内存多级页表",
            "我之前学过的快速排序三路划分最坏情况怎么证明",
            "C++20 协程和 RISC-V 页表区别",
        ):
            self.assertFalse(has_personal_or_decision_intent(neg), f"False P=True on generic query: {neg}")

        # First-person self-reference, autonomy boundaries, pro-drop colloquial schedules/deadlines/checks & states MUST be P=True
        for pos in (
            "我的手腕伤好些了吗",
            "我笔记网站对外链追踪怎么规定的",
            "我后来还去不去参加那个比赛了",
            "我对性能测试有什么规矩",
            "AI能不能直接替我拍板做决定",
            "计网几号考",
            "报告打印了吗",
            "下周有什么课",
            "好累今天脑子彻底转不动了",
            "核对画像",
        ):
            self.assertTrue(has_personal_or_decision_intent(pos), f"Missed P=True on personal query: {pos}")

        text = "用 C++20 在 RISC-V 和 x86_64 排查 crc32c_hw 以及 bge-small-zh-v1.5 与 index.rev"
        tech = extract_tech_tokens(text)
        for expected in ("c++20", "risc-v", "x86_64", "crc32c_hw", "bge-small-zh-v1.5", "index.rev"):
            self.assertIn(expected, tech)
        fts_toks = set(tokenize_for_fts(text).split())
        for atomic in ("cpp20", "riscv", "x8664", "crc32chw", "indexrev"):
            self.assertIn(atomic, fts_toks)

        long_q = (
            "这个月连续改了好几个底层存储引擎和网络传输模块的异步缓冲设计每天忙得不可开交中间还整理了不少技术文档"
            "最后想确认一下之前给文档站配的离线全文检索工具 DocIndexBuilder 以及构建发布流水线怎么部署的"
        )
        selected = select_query_tokens(long_q, max_tokens=32, priority_terms=("DocIndexBuilder",))
        self.assertLessEqual(len(selected), 32)
        self.assertIn("docindexbuilder", selected)
        self.assertIn("部署", selected)

    def test_orthogonal_2d_policy_four_critical_scenarios_and_decay(self) -> None:
        today_d = date(2026, 12, 20)

        # 1. Pure generic tech query -> Layer 0 blocked
        ctx_tech = build_policy_context("TCP 要不要开 Nagle 算法", self.registry, workspace_paths=["/workspace/algo"])
        self.assertFalse(ctx_tech.has_personal_or_decision)
        self.assertEqual(ctx_tech.matched_entities, ())
        dec1 = evaluate_candidate_policy("project_decision", ["ent_chronoskv"], "2026-12-12", ctx_tech, today=today_d)
        self.assertFalse(dec1.allowed)
        self.assertEqual(dec1.reason, "blocked:pure_tech_howto")

        # 2. Coding dir venting fatigue -> P=True OR E={chronoskv} -> emotional_pulse ALLOWED
        ctx_vent = build_policy_context("好累今天脑子彻底转不动了", self.registry, workspace_paths=["/workspace/ChronosKV"])
        self.assertTrue(ctx_vent.has_personal_or_decision)
        self.assertIn("ent_chronoskv", ctx_vent.matched_entities)
        self.assertTrue(evaluate_candidate_policy("emotional_pulse", [], "2026-12-19", ctx_vent, today=today_d).allowed)

        # 3. Anchor cross-dir query -> E={chronoskv} allows chronoskv hard_constraint
        ctx_anchor = build_policy_context("WalSegment 的 crc32c_hw 校验规定", self.registry, workspace_paths=["/workspace/other"])
        self.assertIn("ent_chronoskv", ctx_anchor.matched_entities)
        self.assertTrue(evaluate_candidate_policy("hard_constraint", ["ent_chronoskv"], "2026-10-12", ctx_anchor, today=today_d).allowed)

        # 4. ChronosKV dir pure coding -> chronoskv constraint & entity-bound watching pattern ALLOWED, pulse & leafnotes BLOCKED
        ctx_code = build_policy_context("检查顺序追加写入时的扇区对齐和刷盘批次大小", self.registry, workspace_paths=["/workspace/ChronosKV"])
        self.assertFalse(ctx_code.has_personal_or_decision)
        self.assertEqual(ctx_code.matched_entities, ("ent_chronoskv",))
        d_hc = evaluate_candidate_policy("hard_constraint", ["ent_chronoskv"], "2026-10-12", ctx_code, today=today_d)
        d_wp = evaluate_candidate_policy("personal_pattern", ["ent_chronoskv"], "2026-12-10", ctx_code, today=today_d)
        d_gp = evaluate_candidate_policy("personal_pattern", [], "2026-12-10", ctx_code, today=today_d)
        d_ep = evaluate_candidate_policy("emotional_pulse", ["ent_chronoskv"], "2026-12-19", ctx_code, today=today_d)
        d_ln = evaluate_candidate_policy("milestone", ["ent_leafnotes"], "2026-12-02", ctx_code, today=today_d)
        self.assertTrue(d_hc.allowed)
        self.assertEqual(d_hc.decay_weight, 1.0)
        self.assertTrue(d_wp.allowed, "Entity-bound ## 观察中 pattern must be visible in matching project queries")
        self.assertFalse(d_gp.allowed, "Unbound general personal_pattern must stay suppressed in pure coding")
        self.assertFalse(d_ep.allowed, "emotional_pulse must stay suppressed in pure coding even if entity-tagged")
        self.assertEqual(d_ep.reason, "blocked:pulse_suppressed_in_coding")
        self.assertFalse(d_ln.allowed)
        self.assertEqual(d_ln.reason, "blocked:entity_mismatch")

        self.assertEqual(type_recency_decay("hard_constraint", "2026-01-01", today_d), 1.0)
        self.assertGreater(
            type_recency_decay("project_decision", "2026-11-20", today_d),
            type_recency_decay("emotional_pulse", "2026-11-20", today_d),
        )

    def test_pre_rrf_policy_mask_bayesian_zscore_and_top6_reranker(self) -> None:
        import numpy as np
        from memcore.retrieval.daemon_retrieve import run_daemon_retrieve
        from memcore.retrieval.policy import PolicyContext

        q_vec = np.array([1.0, 0.0], dtype=np.float32)
        # 15 high-sim disallowed emotional_pulse distractors + 7 allowed ChronosKV entries (sim 0.62..0.50)
        sims_target = [0.92] * 15 + [0.62, 0.58, 0.56, 0.54, 0.52, 0.51, 0.50]
        vecs = np.array([[s, (1.0 - s * s) ** 0.5] for s in sims_target], dtype=np.float32)
        meta: list[dict[str, object]] = []
        for i in range(15):
            meta.append({
                "mem_id": f"ep{i}", "doc_date": "2026-12-19", "section": "样本",
                "memory_type": "emotional_pulse", "entity_ids": [], "title": f"ep{i}",
                "fact": f"pulse {i}", "inference": "", "searchable_text": f"pulse {i}", "display_text": f"pulse {i}",
            })
        for j in range(7):
            meta.append({
                "mem_id": f"ck{j}", "doc_date": "2026-12-12", "section": "样本",
                "memory_type": "hard_constraint", "entity_ids": ["ent_chronoskv"], "title": f"ck{j}",
                "fact": f"chronos {j}", "inference": "", "searchable_text": f"chronos {j}", "display_text": f"chronos {j}",
            })
        id_to_idx = {str(m["mem_id"]): idx for idx, m in enumerate(meta)}
        bm25 = {f"ck{j}": (0.45, 2) for j in range(7)}

        # Even with 15 higher-sim emotional_pulse items, pre-RRF mask ensures ChronosKV items aren't evicted from Top-12!
        explicit_ctx = PolicyContext(False, False, ("ent_chronoskv",), (), (), ("ent_chronoskv",))
        seen_batches: list[int] = []

        class _StubReranker:
            def score(self, _q: str, docs: list[str]) -> list[float]:
                seen_batches.append(len(docs))
                return [0.40 for _ in docs]

        r_rr = run_daemon_retrieve(vecs, meta, id_to_idx, "ChronosKV WalSegment", q_vec, bm25, explicit_ctx, reranker=_StubReranker(), top_rerank=6)
        self.assertEqual(seen_batches[-1], 6, "Top-6 reranker pool must receive up to 6 allowed survivors")
        self.assertEqual(r_rr["policy_pruned"], 15)
        self.assertTrue(all(c["mem_id"].startswith("ck") for c in r_rr["candidates"]))

        # When 0 entries are allowed, short-circuit with 0 reranker calls
        blocked_ctx = PolicyContext(False, False, ("ent_leafnotes",), (), (), ("ent_leafnotes",))
        before_calls = len(seen_batches)
        r_zero = run_daemon_retrieve(vecs, meta, id_to_idx, "LeafNotes", q_vec, bm25, blocked_ctx, reranker=_StubReranker())
        self.assertEqual(r_zero["candidates"], [])
        self.assertEqual(len(seen_batches), before_calls, "0 allowed chunks must execute 0 reranker calls")

        # Ambient CWD hit with flat plateau similarity rejected by Bayesian Z-score gate
        flat_vecs = np.array([[0.55, (1.0 - 0.55 * 0.55) ** 0.5] for _ in range(20)], dtype=np.float32)
        flat_meta = [
            {
                "mem_id": f"f{i}", "doc_date": "2026-12-12", "section": "样本",
                "memory_type": "project_decision", "entity_ids": ["ent_chronoskv"], "title": f"f{i}",
                "fact": f"f{i}", "inference": "", "searchable_text": f"f{i}", "display_text": f"f{i}",
            }
            for i in range(20)
        ]
        amb_ctx = PolicyContext(False, False, (), ("ent_chronoskv",), (), ("ent_chronoskv",))
        r_flat = run_daemon_retrieve(flat_vecs, flat_meta, {f"f{i}": i for i in range(20)}, "红黑树左旋", q_vec, {}, amb_ctx, reranker=None)
        self.assertEqual(r_flat["candidates"], [])

    def test_rolling_topic_anchor_duplicate_log_config_wiring_and_mmr(self) -> None:
        # 1. MMR, inference-preserving truncation & /compact sliding window
        cands = [
            {"mem_id": "c1", "fused": 0.90, "text": "ChronosKV 基准测试纪律"},
            {"mem_id": "c2", "fused": 0.85, "text": "ChronosKV 基准测试重复版本"},
            {"mem_id": "c3", "fused": 0.80, "text": "WalSegment crc32c_hw 校验约束"},
        ]
        pair_sims = {"c1|c2": 0.88, "c2|c1": 0.88, "c1|c3": 0.20, "c3|c1": 0.20, "c2|c3": 0.22, "c3|c2": 0.22}
        self.assertEqual([s["mem_id"] for s in apply_mmr(cands, pair_sims, top_k=2, lam=0.75)], ["c1", "c3"])

        long_fact = "在开发系统级时序引擎时经历了长达数周的写放大剖析与断电故障注入对比实验，" * 10
        rendered = format_hit_preserving_inference(
            {"title": "基准纪律。", "fact": long_fact, "inference": "→ 极度看重工程数据溯源｜推断", "text": f"**基准纪律。** {long_fact} → 极度看重工程数据溯源｜推断"},
            max_item_chars=260,
        )
        self.assertIn("**基准纪律。**", rendered)
        self.assertIn("→ 极度看重工程数据溯源｜推断", rendered)

        w_json = update_injected_window({}, ["m1"], now_ts=1000.0, cur_turn_seq=1)
        self.assertEqual(parse_injected_window(w_json, now_ts=1120.0, cur_turn_seq=3)[1], {"m1"})
        self.assertEqual(parse_injected_window(w_json, now_ts=1200.0, cur_turn_seq=9)[1], set())
        self.assertEqual(parse_injected_window(w_json, now_ts=2900.0, cur_turn_seq=2)[1], set())

        s_json = update_sliding_entities([], ["ent_a"], window=3)
        for ents in (["ent_b"], [], ["ent_c"]):
            s_json = update_sliding_entities(parse_sliding_entities(s_json)[0], ents, window=3)
        self.assertEqual(parse_sliding_entities(s_json)[1], ["ent_b", "ent_c"])

        # 2. Rolling topic_anchor isolation, duplicate_input log & memcore.toml config wiring
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            for p in (DEMO_VAULT / "observations").glob("*.md"):
                (paths.observations_dir / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
            (paths.state_dir / "entities.json").write_text(
                (DEMO_VAULT / "state" / "entities.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (paths.state_dir / "memcore.toml").write_text("[retrieval]\ntop_k = 1\ndedup_window_turns = 2\n", encoding="utf-8")
            sync_index_db(paths, use_daemon=False)

            # memcore.toml top_k=1 honored by retrieve_v4 when top_k is omitted
            res_cfg = retrieve_v4("ChronosKV WalSegment crc32c_hw 校验规定", profile_dir=paths.root, use_daemon=False)
            self.assertLessEqual(len(res_cfg["hits"]), 1)

            # Turn 1 personal query -> sets topic_anchor; Turn 2 duplicate -> logged as skipped/duplicate_input
            q1 = "我之前给 ChronosKV 的 WalSegment 写盘校验定过什么规定"
            b1 = run_session_hook_recall_v4("claude:roll", q1, profile_dir=paths.root, use_daemon=False, now_ts=1000.0)
            self.assertIn("crc32c_hw", b1)
            b_dup = run_session_hook_recall_v4("claude:roll", q1, profile_dir=paths.root, use_daemon=False, now_ts=1010.0)
            self.assertEqual(b_dup, "")

            # Turn 3 generic non-personal query -> NOT polluted by Turn 1 topic_anchor, and rolls topic_anchor forward!
            q_gen = "TCP 要不要开 Nagle 算法和延迟确认机制"
            b_gen = run_session_hook_recall_v4("claude:roll", q_gen, profile_dir=paths.root, use_daemon=False, now_ts=1020.0)
            self.assertEqual(b_gen, "")

            rt = sqlite3.connect(f"file:{paths.runtime_db}?mode=ro", uri=True)
            try:
                dup_logs = rt.execute("SELECT mode, skip_reason FROM recall_logs WHERE skip_reason = 'duplicate_input'").fetchall()
                self.assertEqual(dup_logs, [("skipped", "duplicate_input")])
                anchor = rt.execute("SELECT topic_anchor FROM hook_dedup WHERE conversation_id = 'claude:roll'").fetchone()[0]
                self.assertIn("Nagle", anchor, "Substantive new query must roll topic_anchor forward")
            finally:
                rt.close()

            # Explain CLI & Layer 0 short-circuit check
            exp_tech = run_explain("TCP 要不要开 Nagle 算法", cwd="/workspace/algo", vault_dir=paths.root, use_daemon=False)
            self.assertIn("blocked:pure_tech_howto", exp_tech)
            exp_hit = run_explain("WalSegment crc32c_hw 校验规定", cwd="/workspace/other", vault_dir=paths.root, use_daemon=False)
            self.assertIn("20261012-ck0001", exp_hit)

        # Verify retrieval_bench.json has >= 64 cases & 0 real-owner privacy leaks across ALL benchmarks/
        bench = json.loads(BENCH_FILE.read_text(encoding="utf-8"))
        total_cases = sum(len(bench[k]) for k in ("q1_positive", "q2_hard_negative", "q3_bitemporal", "q4_skip_and_compact"))
        self.assertGreaterEqual(total_cases, 64)
        bench_root = REPO_ROOT / "tests" / "benchmarks"
        # Bind the entire reviewed synthetic corpus without shipping a list of private names.
        corpus = hashlib.sha256()
        for p in sorted(bench_root.rglob("*")):
            if p.is_file() and p.name != ".DS_Store" and "__pycache__" not in p.parts:
                txt = p.read_text(encoding="utf-8")
                corpus.update(p.relative_to(bench_root).as_posix().encode() + b"\0" + txt.encode() + b"\0")
                self.assertIsNone(HOME_PATH.search(txt))
                if len(Path.home().name) > 4:
                    self.assertNotIn(Path.home().name, txt, f"Host username leaked into benchmarks/{p.name}")

        self.assertEqual(corpus.hexdigest(), "1b45f639fb2a230a98fb1aa1f1c6de870df6f14aac9a2430e83b59eba506e88f")

        # Verify zero heavy ML imports in hooks/pipeline import chain
        code = (
            "import json, sys; import memcore.hooks.cli; import memcore.retrieval.pipeline; "
            "print(json.dumps([m for m in ('numpy','onnxruntime','tokenizers','socketserver') if m in sys.modules]))"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=PYTHON_ENV, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(proc.stdout.strip()), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
