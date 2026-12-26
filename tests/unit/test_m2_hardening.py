"""M2 Deep Hardening Tests: Multi-Slice Grounding, Reconcile Fail-Closed, Mid-Batch Budget & Drift Atomicity."""

from __future__ import annotations

import json
import tempfile
import unittest

from memcore.config import VaultPaths
from memcore.ingest.extractor import EvidenceSpan, MemoryCandidate
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.reconciler import (
    ExistingMemory,
    ReconcileFailClosedError,
    find_related_active,
)
from memcore.ingest.slicer import Turn, slice_session_turns
from memcore.ingest.verifier import (
    check_date_window_and_numbers,
    quote_coverage,
    verify_candidates,
)
from memcore.providers.llm import DailyBudgetExceededError, LLMResponse, ScriptedLLMProvider
from memcore.state.working_sm import WorkingItem, WorkingState, save_working_state
from memcore.storage.index_db import sync_index_db
from memcore.storage.locks import FileDriftError
from memcore.storage.runtime_db import open_runtime_db


class M2HardeningTests(unittest.TestCase):
    def test_multi_slice_single_session_preserves_slice1_and_slice3_with_exact_spans(self) -> None:
        turns: list[Turn] = []
        # Build 12 turns so max_chars=700 splits one session into >= 3 slices
        turns.append(Turn(1, "2026-12-10 10:00", "user", "第一片真实记忆：决定把 ChronosKV 的 WAL 校验改为 CRC32C 硬件加速。" + ("补充" * 90)))
        for i in range(2, 11):
            turns.append(Turn(i, "2026-12-11 11:00", "assistant" if i % 2 == 0 else "user", f"中间讨论轮次 {i}：" + ("铺垫内容" * 70)))
        turns.append(Turn(12, "2026-12-14 19:00", "user", "第三片真实记忆：确认 VortexRPC 的超时上限设为 450ms。"))

        slices = slice_session_turns("agy:longsess", turns, max_chars=700, overlap_turns=2)
        self.assertGreaterEqual(len(slices), 3)
        sl_first, sl_last = slices[0], slices[-1]

        # Candidate 1 cites bare source_key (must resolve to sl_first & write exact span_tag + validate 2026-12-10 date!)
        c1 = MemoryCandidate(
            section="sample",
            source_id="agy:longsess",
            span_tag="",
            event_date="2026-12-10",
            memory_type="project_decision",
            title="WAL 校验算法选定",
            fact="决定把 ChronosKV 的 WAL 校验改为 CRC32C 硬件加速。",
            evidence_spans=[EvidenceSpan(turn_idx=0, quote="决定把 ChronosKV 的 WAL 校验改为 CRC32C 硬件加速")],
        )
        # Candidate 2 cites exact span_tag of last slice
        c2 = MemoryCandidate(
            section="sample",
            source_id=sl_last.span_tag,
            span_tag=sl_last.span_tag,
            event_date="2026-12-14",
            memory_type="hard_constraint",
            title="VortexRPC 超时上限",
            fact="确认 VortexRPC 的超时上限设为 450ms。",
            evidence_spans=[EvidenceSpan(turn_idx=len(sl_last.turns) - 1, quote="确认 VortexRPC 的超时上限设为 450ms")],
        )
        nli = ScriptedLLMProvider(
            [
                json.dumps({"verdict": "ENTAILED", "reason": "ok1"}),
                json.dumps({"verdict": "ENTAILED", "reason": "ok2"}),
            ]
        )
        out = verify_candidates([c1, c2], slices, nli)
        self.assertEqual(len(out.accepted), 2, f"Rejected unexpectedly: {out.rejected}")
        self.assertEqual(out.accepted[0].span_tag, sl_first.span_tag)
        self.assertEqual(out.accepted[1].span_tag, sl_last.span_tag)

    def test_reconciler_hallucinated_old_mem_id_fails_closed_without_killing_related0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            obs_file = paths.observations_dir / "2026-12-18.md"
            obs_file.write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n"
                "1. **保留旧记忆。** ChronosKV 采用 LSM 压缩策略。 <!-- mem:id=20261218-aa0001 type=project_decision ent=ent_chronoskv -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)

            sess = RawSessionInput("agy:recfail", [Turn(1, "2026-12-19 10:00", "user", "ChronosKV 改为分层压缩策略并保持 LSM 架构")])
            cand = {
                "section": "sample", "source_id": "agy:recfail", "event_date": "2026-12-19",
                "memory_type": "project_decision", "title": "压缩策略更新", "entity_ids": ["ent_chronoskv"],
                "fact": "ChronosKV 改为分层压缩策略并保持 LSM 架构。",
                "evidence_spans": [{"turn_idx": 0, "quote": "ChronosKV 改为分层压缩策略并保持 LSM 架构"}],
            }
            ext_llm = ScriptedLLMProvider([LLMResponse(json.dumps({"memory_candidates": [cand], "working_ops": []}), prompt_tokens=300)])
            nli_llm = ScriptedLLMProvider([LLMResponse(json.dumps({"verdict": "ENTAILED", "reason": "ok"}), prompt_tokens=200)])
            # Both attempts hallucinate a non-existent old_mem_id -> MUST raise ReconcileFailClosedError!
            rec_llm = ScriptedLLMProvider(
                [
                    LLMResponse(json.dumps({"action": "SUPERSEDE", "old_mem_id": "20261218-ffffff", "reason": "bad1"}), prompt_tokens=150),
                    LLMResponse(json.dumps({"action": "SUPERSEDE", "old_mem_id": "", "reason": "bad2"}), prompt_tokens=150),
                ]
            )
            with self.assertRaises(ReconcileFailClosedError):
                run_ingest_batch(paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, reconcile_provider=rec_llm, today="2026-12-19")
            self.assertEqual(len(rec_llm.calls), 2)
            self.assertNotIn("superseded", obs_file.read_text(encoding="utf-8"), "Innocent related[0] must NEVER be killed")

    def test_mid_batch_budget_breaker_and_file_drift_zero_ghost_side_effects(self) -> None:
        # 1) Mid-batch budget breaker fires before Stage 2 NLI call and logs Stage 1 spent tokens
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            sess = RawSessionInput("agy:budget", [Turn(1, "2026-12-19 10:00", "user", "确定测试预算熔断逻辑正常生效")])
            cand = {
                "section": "sample", "source_id": "agy:budget", "event_date": "2026-12-19",
                "memory_type": "fact", "title": "预算熔断", "fact": "确定测试预算熔断逻辑正常生效。",
                "evidence_spans": [{"turn_idx": 0, "quote": "确定测试预算熔断逻辑正常生效"}],
            }
            ext_llm = ScriptedLLMProvider([LLMResponse(json.dumps({"memory_candidates": [cand], "working_ops": []}), prompt_tokens=1500)])
            nli_llm = ScriptedLLMProvider([LLMResponse(json.dumps({"verdict": "ENTAILED", "reason": "ok"}), prompt_tokens=500)])
            with self.assertRaises(DailyBudgetExceededError):
                run_ingest_batch(paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, daily_token_limit=1000, today="2026-12-19")
            self.assertEqual(len(nli_llm.calls), 0, "Breaker must stop Stage 2 BEFORE calling NLI")
            rt = open_runtime_db(paths.runtime_db)
            try:
                self.assertEqual(rt.execute("SELECT count(*) FROM cursors").fetchone()[0], 0)
                row = rt.execute("SELECT status, prompt_tokens FROM runs ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(row, ("daily_budget_exceeded", 1500))
            finally:
                rt.close()

        # 2) FileDriftError during commit -> 0 ghost working_archive, 0 ghost hallucination_rejects, spent tokens logged!
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.working_md.write_text("# WORKING\n", encoding="utf-8")
            w_state = WorkingState(
                updated_at="2026-12-18",
                items=[WorkingItem("w-dec-01", "decisions", "缓存方案", "待拍板", [], updated_at="2026-12-18")],
            )
            save_working_state(paths.state_dir / "working.json", w_state)

            sess = RawSessionInput("agy:drift", [Turn(1, "2026-12-19 10:00", "user", "讨论并发修改与原子提交")])
            # One rejected candidate (Gate 2 fabricated number 9999) + one working resolve op
            bad_cand = {
                "section": "sample", "source_id": "agy:drift", "event_date": "2026-12-19",
                "memory_type": "fact", "title": "虚假数字", "fact": "性能提升了 9999 倍。",
                "evidence_spans": [{"turn_idx": 0, "quote": "讨论并发修改与原子提交"}],
            }

            def _drift_during_stage1(_msgs: list[dict[str, str]]) -> LLMResponse:
                paths.working_md.write_text("# WORKING EDITED EXTERNALLY\n", encoding="utf-8")
                return LLMResponse(
                    json.dumps(
                        {
                            "memory_candidates": [bad_cand],
                            "working_ops": [{"op": "resolve", "item_id": "w-dec-01", "resolution_note": "外部已改"}],
                        }
                    ),
                    prompt_tokens=777,
                )

            ext_llm = ScriptedLLMProvider(handler=_drift_during_stage1)
            with self.assertRaises(FileDriftError):
                run_ingest_batch(paths, [sess], extract_provider=ext_llm, today="2026-12-19")
            self.assertFalse((paths.state_dir / "working_archive.jsonl").exists(), "No ghost archive on FileDriftError")
            rt = open_runtime_db(paths.runtime_db)
            try:
                self.assertEqual(rt.execute("SELECT count(*) FROM hallucination_rejects").fetchone()[0], 0, "No ghost rejects on FileDriftError")
                self.assertEqual(rt.execute("SELECT count(*) FROM cursors").fetchone()[0], 0)
                row = rt.execute("SELECT status, prompt_tokens FROM runs ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(row, ("aborted_FileDriftError", 777))
            finally:
                rt.close()

    def test_contiguous_quote_typed_numbers_and_polarity_noop_guard(self) -> None:
        # 1. Scattered single-char matches MUST NOT pass quote_coverage >= 0.80
        self.assertLess(quote_coverage("甲乙丙丁戊己庚辛", "甲x乙y丙z丁w戊a己b庚c辛"), 0.2)
        self.assertEqual(quote_coverage("决定改用CRC32C", "今天决定改用CRC32C做校验"), 1.0)
        self.assertEqual(quote_coverage("甲乙丙", "甲x乙y丙"), 0.0)

        # 2. Typed unit mismatch blocked ("10月"/"10个" must NOT ground "10%" / "¥10" / "10ms")
        sl = slice_session_turns("agy:u1", [Turn(1, "2026-12-19 10:00", "user", "10月整理了10个测试样本，耗时百分之十")], default_date="2026-12-19")[0]
        cited = ["[T0 | 2026-12-19 10:00 | user] 10月整理了10个测试样本，耗时百分之十"]
        ok_pct, _ = check_date_window_and_numbers(
            MemoryCandidate("sample", "agy:u1", sl.span_tag, "2026-12-19", "fact", "占比", "耗时占比10%。"), sl, cited
        )
        self.assertTrue(ok_pct, "百分之十 should ground 10%")
        ok_money, r_money = check_date_window_and_numbers(
            MemoryCandidate("sample", "agy:u1", sl.span_tag, "2026-12-19", "fact", "费用", "花了¥10买样本。"), sl, cited
        )
        self.assertFalse(ok_money)
        self.assertIn("money:10", r_money)
        ok_ms, r_ms = check_date_window_and_numbers(
            MemoryCandidate("sample", "agy:u1", sl.span_tag, "2026-12-19", "fact", "延迟", "耗时10ms完成。"), sl, cited
        )
        self.assertFalse(ok_ms)
        self.assertIn("unit:ms:10", r_ms)
        ok_sec, r_sec = check_date_window_and_numbers(
            MemoryCandidate("sample", "agy:u1", sl.span_tag, "2026-12-19", "fact", "秒数", "耗时10秒完成。"), sl, cited
        )
        self.assertFalse(ok_sec)
        self.assertIn("unit:sec:10", r_sec)
        ok_deg, r_deg = check_date_window_and_numbers(
            MemoryCandidate("sample", "agy:u1", sl.span_tag, "2026-12-19", "fact", "温度", "升温10度。"), sl, cited
        )
        self.assertFalse(ok_deg)
        self.assertIn("unit:deg:10", r_deg)

        # 3. Polarity flip & number mismatch MUST NEVER short-circuit as local NOOP
        old = ExistingMemory("20261210-aa1122", "obs.md", "2026-12-10", "样本", "微电网大赛", "决定参加全国微电网仿真大赛。", "")
        cand_flip = MemoryCandidate("sample", "agy:p1", "agy:p1@L1-L1", "2026-12-19", "project_decision", "微电网大赛", "决定不参加全国微电网仿真大赛。")
        is_noop, related = find_related_active(cand_flip, [(old, None)])
        self.assertFalse(is_noop, "Polarity reversal must NEVER short-circuit NOOP")
        self.assertEqual([m.mem_id for m in related], ["20261210-aa1122"])

        # 4. Exact mem_id boundary match (no prefix kill) & pre-populated used_ids collision safety
        from memcore.ingest.reconciler import ReconcileDecision, _mark_mem_id_superseded, prepare_reconcile_writes

        md_pref = "1. **长ID条目。** 保留原样。 <!-- mem:id=20261218-aa0001 type=fact -->\n"
        patched_pref, did_pref = _mark_mem_id_superseded(md_pref, "20261218-aa0", "20261219-bb0001", "2026-12-19", "test")
        self.assertFalse(did_pref, "Prefix old_mem_id must NEVER substring-match longer mem_id")
        self.assertNotIn("superseded", patched_pref)

        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            c_dup = MemoryCandidate("sample", "agy:d1", "agy:d1@L1-L1", "2026-12-19", "fact", "固定标题。", "固定事实。")
            # Pre-compute the first deterministic mem_id and plant it on disk
            from memcore.state.migrate import derive_deterministic_mem_id

            first_id = derive_deterministic_mem_id("2026-12-19", "**固定标题。** 固定事实。", set())
            (paths.observations_dir / "2026-12-19.md").write_text(
                f"# 观察日志 · 2026-12-19\n\n## 今日样本\n\n1. **既有条目。** 占用同ID。 <!-- mem:id={first_id} type=fact -->\n",
                encoding="utf-8",
            )
            _, created = prepare_reconcile_writes([ReconcileDecision("ADD", c_dup)], paths, today="2026-12-19")
            self.assertEqual(len(created), 1)
            self.assertNotEqual(created[0], first_id, "prepare_reconcile_writes must pre-seed used_ids from disk")

            # Also verify chunks_fts updates doc_date when an active chunk moves dates
            (paths.observations_dir / "2026-12-19.md").unlink()
            (paths.observations_dir / "2026-12-18.md").write_text(
                f"# 观察日志 · 2026-12-18\n\n## 今日样本\n\n1. **迁移日期。** 内容不变。 <!-- mem:id={first_id} type=fact -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)
            (paths.observations_dir / "2026-12-18.md").unlink()
            (paths.observations_dir / "2026-12-20.md").write_text(
                f"# 观察日志 · 2026-12-20\n\n## 今日样本\n\n1. **迁移日期。** 内容不变。 <!-- mem:id={first_id} type=fact -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)
            import sqlite3

            ic = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                fts_date = ic.execute("SELECT doc_date FROM chunks_fts WHERE mem_id = ?", (first_id,)).fetchone()[0]
                self.assertEqual(fts_date, "2026-12-20")
            finally:
                ic.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
