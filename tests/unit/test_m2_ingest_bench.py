"""M2 12-Group Adversarial Extraction, Verification, Reconciliation & FinOps Benchmark Tests."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

from memcore.config import VaultPaths
from memcore.ingest.extractor import Stage1FailClosedError
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.reconciler import ReconcileFailClosedError
from memcore.ingest.slicer import Turn
from memcore.ingest.verifier import NLIFailClosedError
from memcore.providers.llm import (
    DailyBudgetExceededError,
    LLMProviderError,
    LLMResponse,
    ScriptedLLMProvider,
)
from memcore.state.entities import EntityRegistry
from memcore.storage.index_db import sync_index_db
from memcore.storage.runtime_db import open_runtime_db

BENCH_PATH = REPO_ROOT / "tests" / "benchmarks" / "extraction_bench.json"
DEMO_ENTITIES_PATH = REPO_ROOT / "tests" / "benchmarks" / "demo_vault" / "state" / "entities.json"


def _load_bench_groups() -> dict[str, dict]:
    raw = json.loads(BENCH_PATH.read_text(encoding="utf-8"))
    return {g["id"]: g for g in raw["groups"]}


class M2AdversarialBenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.groups = _load_bench_groups()
        cls.registry = EntityRegistry.from_file(DEMO_ENTITIES_PATH)

    def test_benchmark_json_has_all_12_groups(self) -> None:
        self.assertEqual(len(self.groups), 12)

    def test_b01_true_quote_false_extrapolation_nli_isolated_reject(self) -> None:
        g = self.groups["B01_true_quote_false_extrapolation_nli_reject"]
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.profile_md.write_text("# PROFILE\nSECRET_PROFILE_BIAS_MARKER_999\n", encoding="utf-8")
            paths.working_md.write_text("# WORKING\nSECRET_WORKING_BIAS_MARKER_888\n", encoding="utf-8")

            ext_llm = ScriptedLLMProvider([json.dumps({"memory_candidates": [g["candidate"]], "working_ops": []})])
            nli_llm = ScriptedLLMProvider([json.dumps(g["nli_verdict"])])
            sess = RawSessionInput(
                source_key=g["session"]["source_key"],
                turns=[Turn(**t) for t in g["session"]["turns"]],
            )
            res = run_ingest_batch(paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, today="2026-12-17")
            self.assertEqual(res["accepted"], 0)
            self.assertEqual(res["rejected"], 1)
            self.assertEqual(res["reject_details"][0]["stage"], "gate3_nli")
            # Gate 3 NLI prompt MUST be physically isolated from PROFILE.md & working.md
            nli_prompt_text = json.dumps(nli_llm.calls[0], ensure_ascii=False)
            self.assertNotIn("SECRET_PROFILE_BIAS_MARKER_999", nli_prompt_text)
            self.assertNotIn("SECRET_WORKING_BIAS_MARKER_888", nli_prompt_text)

            rt = open_runtime_db(paths.runtime_db)
            try:
                rej_rows = rt.execute("SELECT stage, verdict FROM hallucination_rejects").fetchall()
                self.assertEqual(rej_rows, [("gate3_nli", "EXTRAPOLATED")])
            finally:
                rt.close()

    def test_b02_b03_b04_multi_span_cn_numerals_relative_date_and_fabricated_numbers(self) -> None:
        g2 = self.groups["B02_cross_turn_multi_span_true_fact_accepted"]
        g3 = self.groups["B03_cn_numeral_and_relative_date_not_false_killed"]
        g4 = self.groups["B04_fabricated_high_risk_number_blocked"]
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            sessions = [
                RawSessionInput(g2["session"]["source_key"], [Turn(**t) for t in g2["session"]["turns"]]),
                RawSessionInput(g3["session"]["source_key"], [Turn(**t) for t in g3["session"]["turns"]]),
                RawSessionInput(g4["session"]["source_key"], [Turn(**t) for t in g4["session"]["turns"]]),
            ]
            ext_llm = ScriptedLLMProvider(
                [json.dumps({"memory_candidates": [g2["candidate"], g3["candidate"], g4["candidate"]], "working_ops": []})]
            )
            # Only B02 and B03 reach NLI; B04 is killed deterministically by Gate 2 before NLI!
            nli_llm = ScriptedLLMProvider([json.dumps(g2["nli_verdict"]), json.dumps(g3["nli_verdict"])])
            res = run_ingest_batch(
                paths, sessions, extract_provider=ext_llm, nli_provider=nli_llm, registry=self.registry, today="2026-12-19"
            )
            self.assertEqual(res["accepted"], 2)
            self.assertEqual(res["rejected"], 1)
            self.assertEqual(res["reject_details"][0]["stage"], "gate2_date_num")
            self.assertIn("3270", res["reject_details"][0]["reason"])
            self.assertEqual(len(nli_llm.calls), 2)

    def test_b05_nli_failure_fail_closed_preserves_cursors_and_logs_tokens(self) -> None:
        g2 = self.groups["B02_cross_turn_multi_span_true_fact_accepted"]
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            sess = RawSessionInput(g2["session"]["source_key"], [Turn(**t) for t in g2["session"]["turns"]])
            ext_llm = ScriptedLLMProvider(
                [LLMResponse(content=json.dumps({"memory_candidates": [g2["candidate"]], "working_ops": []}), prompt_tokens=500, completion_tokens=100)]
            )
            failing_nli = ScriptedLLMProvider([LLMProviderError("timeout-1"), "not-valid-json"])
            with self.assertRaises(NLIFailClosedError):
                run_ingest_batch(paths, [sess], extract_provider=ext_llm, nli_provider=failing_nli, today="2026-12-18")

            self.assertEqual(len(failing_nli.calls), 2, "Must retry once before failing closed")
            self.assertFalse((paths.observations_dir / "2026-12-18.md").exists())
            rt = open_runtime_db(paths.runtime_db)
            try:
                self.assertEqual(rt.execute("SELECT count(*) FROM cursors").fetchone()[0], 0, "Cursors must NOT advance on NLI fail-closed")
                run_row = rt.execute("SELECT status, prompt_tokens FROM runs ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(run_row[0], "nli_fail_closed")
                self.assertGreaterEqual(run_row[1], 500)
            finally:
                rt.close()

    def test_b06_high_cosine_contradiction_triggers_supersede_and_fts_exclusion(self) -> None:
        g6 = self.groups["B06_high_cosine_contradiction_supersede"]
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            old_file = paths.observations_dir / "2026-10-18.md"
            old_file.write_text(f"# 观察日志 · 2026-10-18\n\n## 今日样本\n\n{g6['old_entry']}\n", encoding="utf-8")
            sync_index_db(paths, use_daemon=False)

            # Inject high-cosine unit vector into old active chunk to verify >=0.84 is NOT blind-dropped!
            import array

            vec_blob = array.array("f", [1.0, 0.0, 0.0, 0.0]).tobytes()
            c_idx = sqlite3.connect(str(paths.index_db))
            c_idx.execute("UPDATE chunks SET dim = 4, vec = ? WHERE mem_id = '20261018-112233'", (vec_blob,))
            c_idx.commit()
            c_idx.close()

            sess = RawSessionInput("agy:wrist-rec", [Turn(**g6["new_turn"])])
            cand = {
                "section": "sample",
                "source_id": "agy:wrist-rec",
                "event_date": "2026-11-03",
                "memory_type": "fact",
                "title": "手腕恢复可正常骑行",
                "fact": "右手腕已恢复得差不多，不再按有伤处理，可以正常骑行。",
                "evidence_spans": [{"turn_idx": 0, "quote": "右手腕已经恢复得差不多了，不再按有伤处理，可以正常骑行"}],
            }
            ext_llm = ScriptedLLMProvider([json.dumps({"memory_candidates": [cand], "working_ops": []})])
            nli_llm = ScriptedLLMProvider([json.dumps({"verdict": "ENTAILED", "reason": "direct match"})])
            rec_llm = ScriptedLLMProvider([json.dumps({"action": "SUPERSEDE", "old_mem_id": "20261018-112233", "reason": "手腕已恢复推翻旧伤"})])

            res = run_ingest_batch(
                paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, reconcile_provider=rec_llm,
                today="2026-11-03", candidate_vectors={0: [0.95, 0.3122, 0.0, 0.0]},  # cosine = 0.95 > 0.84!
            )
            self.assertEqual(res["decisions"][0][0], "SUPERSEDE")
            self.assertEqual(res["decisions"][0][1], "20261018-112233")
            patched_old = old_file.read_text(encoding="utf-8")
            self.assertIn("id=20261018-112233", patched_old, "Immutable old mem_id must remain unchanged")
            self.assertIn("status=superseded", patched_old)

            # index.sqlite stores both rows (bi-temporal), while chunks_fts strictly indexes active only
            ro = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                self.assertEqual(ro.execute("SELECT status FROM chunks WHERE mem_id = '20261018-112233'").fetchone()[0], "superseded")
                self.assertEqual(ro.execute("SELECT count(*) FROM chunks_fts WHERE mem_id = '20261018-112233'").fetchone()[0], 0)
                self.assertEqual(ro.execute("SELECT count(*) FROM chunks_fts").fetchone()[0], 1)
            finally:
                ro.close()

    def test_b07_cross_6day_5session_single_source_and_per_source_date_window(self) -> None:
        dates = self.groups["B07_cross_6day_5session_single_source_and_date_guard"]["dates"]
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            sessions = [
                RawSessionInput(f"agy:s{i+1}", [Turn(1, f"{d} 12:00", "user", f"第{i+1}天讨论任务进度")])
                for i, d in enumerate(dates)
            ]
            cands = [
                # Invalid "+1" merged source_id -> blocked by Gate 1
                {"section": "sample", "source_id": "agy:s1+1", "event_date": "2026-12-12", "memory_type": "fact", "title": "合并源", "fact": "第1天讨论任务进度", "evidence_spans": [{"turn_idx": 0, "quote": "第1天讨论任务进度"}]},
                # Cross-source date hallucination: agy:s1 is 2026-12-12, but candidate claims 2026-12-17 -> blocked by Gate 2!
                {"section": "sample", "source_id": "agy:s1", "event_date": "2026-12-17", "memory_type": "fact", "title": "跨源日期幻觉", "fact": "第1天讨论任务进度", "evidence_spans": [{"turn_idx": 0, "quote": "第1天讨论任务进度"}]},
                # Valid single-source agy:s5 on 2026-12-17 -> accepted
                {"section": "watching", "source_id": "agy:s5", "event_date": "2026-12-17", "memory_type": "personal_pattern", "title": "观察中合法条目", "fact": "第5天讨论任务进度", "evidence_spans": [{"turn_idx": 0, "quote": "第5天讨论任务进度"}]},
            ]
            ext_llm = ScriptedLLMProvider([json.dumps({"memory_candidates": cands, "working_ops": []})])
            nli_llm = ScriptedLLMProvider([json.dumps({"verdict": "ENTAILED", "reason": "exact"})])
            res = run_ingest_batch(paths, sessions, extract_provider=ext_llm, nli_provider=nli_llm, today="2026-12-17")
            self.assertEqual(res["accepted"], 1)
            self.assertEqual(res["rejected"], 2)
            stages = [r["stage"] for r in res["reject_details"]]
            self.assertEqual(stages, ["gate1_span", "gate2_date_num"])
            md = (paths.observations_dir / "2026-12-17.md").read_text(encoding="utf-8")
            self.assertIn("src=agy:s5@L1-L1", md)
            self.assertNotIn("+1", md)

    def test_b10_finops_200k_daily_budget_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            rt = open_runtime_db(paths.runtime_db)
            rt.execute("INSERT INTO runs(run_at, status, prompt_tokens) VALUES ('2026-12-19 10:00:00', 'ok', 200001)")
            rt.commit()
            rt.close()

            llm = ScriptedLLMProvider([])
            sess = RawSessionInput("claude:b10", [Turn(1, "2026-12-19 23:00", "user", "测试熔断")])
            with self.assertRaises(DailyBudgetExceededError):
                run_ingest_batch(paths, [sess], extract_provider=llm, daily_token_limit=200_000, today="2026-12-19")
            self.assertEqual(len(llm.calls), 0, "Circuit breaker must fire BEFORE any LLM call")

    def test_b11_step1_crash_recovery_span_idempotent_zero_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            sess = RawSessionInput("agy:s99", [Turn(1, "2026-12-19 21:00", "user", "决定周日复盘编译器作业")])
            cand = {
                "section": "sample",
                "source_id": "agy:s99",
                "event_date": "2026-12-19",
                "memory_type": "project_decision",
                "title": "复盘编译器作业",
                "fact": "决定周日复盘编译器作业。",
                "evidence_spans": [{"turn_idx": 0, "quote": "决定周日复盘编译器作业"}],
            }
            ext_llm = ScriptedLLMProvider([json.dumps({"memory_candidates": [cand], "working_ops": []})])
            nli_llm = ScriptedLLMProvider([json.dumps({"verdict": "ENTAILED", "reason": "ok"})])

            # 1st run crashes right after Step 1 (SSOT written with @L1-L1, cursors NOT advanced)
            with self.assertRaisesRegex(RuntimeError, "crash_after_step1"):
                run_ingest_batch(
                    paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, today="2026-12-19",
                    fault_injector=lambda st: (_ for _ in ()).throw(RuntimeError("crash_after_step1")) if st == "after_step1" else None,
                )

            # 2nd run retries same unadvanced session -> span @L1-L1 already committed -> 0 LLM calls, 0 duplicates!
            ext_llm_2 = ScriptedLLMProvider([])
            res2 = run_ingest_batch(paths, [sess], extract_provider=ext_llm_2, today="2026-12-19")
            self.assertEqual(res2["status"], "noop")
            self.assertEqual(res2["skipped_committed_slices"], 1)
            self.assertEqual(len(ext_llm_2.calls), 0)

            ro = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                self.assertEqual(ro.execute("SELECT count(*) FROM chunks").fetchone()[0], 1)
            finally:
                ro.close()

    def test_stage1_and_stage3_fail_closed_record_tokens_for_finops_breaker(self) -> None:
        """P1: Stage 1 & Stage 3 failures must record spent tokens in runs, keep cursors untouched, and feed 200k breaker."""
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            (paths.observations_dir / "2026-12-18.md").write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n1. **刷盘校验策略。** 讨论 ChronosKV WalSegment 校验方案。 <!-- mem:id=20261218-aa0011 type=project_decision ent=ent_chronoskv -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)

            sess = RawSessionInput("agy:fc1", [Turn(1, "2026-12-19 10:00", "user", "ChronosKV WalSegment 校验方案改为硬件 CRC32C")])

            # 1) Stage 1 returns bad JSON twice -> Stage1FailClosedError & tokens recorded!
            s1_bad = ScriptedLLMProvider(
                [LLMResponse("not-json-1", prompt_tokens=1100, completion_tokens=50), LLMResponse("not-json-2", prompt_tokens=1100, completion_tokens=50)]
            )
            with self.assertRaises(Stage1FailClosedError):
                run_ingest_batch(paths, [sess], extract_provider=s1_bad, today="2026-12-19")
            self.assertEqual(len(s1_bad.calls), 2)

            # 2) Stage 3 fails twice -> ReconcileFailClosedError, Stage 1+2+3 tokens recorded, 0 cursors advanced!
            cand = {
                "section": "sample", "source_id": "agy:fc1", "event_date": "2026-12-19",
                "memory_type": "project_decision", "title": "刷盘校验更新",
                "fact": "ChronosKV WalSegment 校验方案改为硬件 CRC32C。", "entity_ids": ["ent_chronoskv"],
                "evidence_spans": [{"turn_idx": 0, "quote": "ChronosKV WalSegment 校验方案改为硬件 CRC32C"}],
            }
            s1_ok = ScriptedLLMProvider([LLMResponse(json.dumps({"memory_candidates": [cand], "working_ops": []}), prompt_tokens=2000)])
            nli_ok = ScriptedLLMProvider([LLMResponse(json.dumps({"verdict": "ENTAILED", "reason": "ok"}), prompt_tokens=800)])
            s3_bad = ScriptedLLMProvider(
                [LLMResponse(json.dumps({"action": "INVALID_ACT"}), prompt_tokens=600), LLMProviderError("s3-timeout")]
            )
            with self.assertRaises(ReconcileFailClosedError):
                run_ingest_batch(
                    paths, [sess], extract_provider=s1_ok, nli_provider=nli_ok, reconcile_provider=s3_bad,
                    today="2026-12-19",
                )
            self.assertEqual(len(s3_bad.calls), 2)
            self.assertFalse((paths.observations_dir / "2026-12-19.md").exists())

            rt = open_runtime_db(paths.runtime_db)
            try:
                self.assertEqual(rt.execute("SELECT count(*) FROM cursors").fetchone()[0], 0)
                rows = rt.execute("SELECT status, prompt_tokens FROM runs ORDER BY id ASC").fetchall()
                self.assertEqual(rows, [("stage1_fail_closed", 2200), ("reconcile_fail_closed", 3400)])
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
