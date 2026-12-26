"""Fail-closed contract shared by CLI, development workflow and CI."""
from __future__ import annotations

import hashlib
import json
import math

HARD_CASES = (
    "chronoskv_mmap_replaced_by_pwrite", "chronoskv_anchor_bloom_v2_cross_dir",
    "devcockpit_hookbroker_timeout", "vortexrpc_non_idempotent_retry_constraint",
    "paraphrase_wrist_injury_cycling_zero_overlap", "paraphrase_pet_allergy_food_natural",
    "paraphrase_gridsim_quit_natural", "paraphrase_collaboration_boundary_natural",
)
MIN_TRIGGERS = 100
WARMUP = 4
WALL_SAMPLES = 24

SUITE_SHA256 = "b428433ac7728b84ca72e833bc3432e8c283f9d9d19205fec12126a4aafba8e0"
COUNTS = {"q1_positive": 26, "q2_hard_negative": 24, "q3_bitemporal": 12, "q4_skip_and_compact": 14}


def suite_digest(bench):
    return hashlib.sha256(json.dumps(bench, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _number(value):
    return type(value) in (float, int) and math.isfinite(value) and value > 0


def _modes(counts, allowed, n):
    return (isinstance(counts, dict) and set(counts) <= allowed
            and all(type(v) is int and v > 0 for v in counts.values()) and sum(counts.values()) == n)


def _stats(sample, allowed, minimum):
    return (type(sample["n"]) is int and sample["n"] >= minimum and sample["timeouts"] == 0
            and _modes(sample["modes"], allowed, sample["n"])
            and all(_number(sample[k]) for k in ("p50", "p95", "max"))
            and sample["p50"] <= sample["p95"] <= sample["max"])


def evaluate_bench_result(data, *, expect_reranker=None):
    try:
        rr = data["reranker_requested"]
        if type(rr) is not bool or (expect_reranker is not None and rr is not expect_reranker):
            return "FAIL", "wrong requested mode"
        if (not isinstance(data["group"], str) or not data["group"]
                or rr == (data["group"] == "group0_no_reranker") or
                (rr and not (isinstance(data["reranker_loaded"], str) and data["reranker_loaded"])) or
                (not rr and data["reranker_loaded"] is not None)):
            return "FAIL", "wrong model group or reranker not loaded"
        allowed = {"hybrid_v4", "hybrid_rerank"} if rr else {"hybrid_v4"}
        if (data["suite_sha256"] != SUITE_SHA256 or data["case_counts"] != COUNTS or data["total_cases"] != 76
                or not _modes(data["correctness_modes"], allowed | {"policy_short_circuit"}, 62)
                or data["correctness_modes"].get("policy_short_circuit") != 18):
            return "FAIL", "suite, count or retrieval mode mismatch"
        if (not all(type(data[key]) in (int, float) for key in (
                "q1_recall_at_3", "q2_fpr", "q3_leak_rate", "q4_accuracy"))
                or data["failures"] != [] or data["q1_hits"] != "26/26" or data["q1_recall_at_3"] != 1
                or not _number(data["q1_mrr"]) or not .98 <= data["q1_mrr"] <= 1
                or data["q2_fp_count"] != "0/24" or data["q2_fpr"] != 0
                or data["q3_leaks"] != "0/12" or data["q3_leak_rate"] != 0 or data["q3_current"] != "6/6"
                or data["q4_passed"] != "14/14" or data["q4_accuracy"] != 1):
            return "FAIL", "accuracy, MRR or Q3 current values failed"
        perf, sample, wall = data["performance"], data["all_active_in_proc_ms"], data["hook_wall_ms"]
        target = perf["min_rerank_triggers"]
        if (perf["hard_cases"] != list(HARD_CASES) or type(target) is not int or target < MIN_TRIGGERS
                or type(perf["warmup"]) is not int or perf["warmup"] < WARMUP
                or perf["warmup_timeouts"] != 0 or not _modes(perf["warmup_modes"], allowed, perf["warmup"])
                or type(perf["max_attempts"]) is not int or sample["n"] > perf["max_attempts"]
                or not _stats(sample, allowed, target) or not _stats(wall, allowed, WALL_SAMPLES)
                or wall["errors"] != 0):
            return "FAIL", "missing performance samples, timeout or unexpected modes"
        triggered = data["rerank_triggered"]
        if type(triggered["n"]) is not int or triggered["n"] != sample["modes"].get("hybrid_rerank", 0):
            return "FAIL", "inconsistent trigger count"
        if rr:
            if (triggered["n"] < target or not wall["modes"].get("hybrid_rerank")
                    or not all(_number(triggered[k]) for k in ("in_proc_p50_ms", "in_proc_p95_ms",
                                                               "rerank_p50_ms", "rerank_p95_ms"))
                    or triggered["in_proc_p95_ms"] >= 55):
                return "FAIL", "insufficient rerank triggers or p95 >= 55ms"
        elif sample["p50"] >= 15:
            return "FAIL", f'in_proc p50={sample["p50"]}ms'
        if wall["p95"] >= 85:
            return "FAIL", f'wall p95={wall["p95"]}ms'
        return "PASS", (f'Q1={data["q1_hits"]} MRR={data["q1_mrr"]} Q2={data["q2_fp_count"]} '
                        f'Q3={data["q3_leaks"]} current={data["q3_current"]} Q4={data["q4_passed"]} '
                        f'in_proc_p50={sample["p50"]}ms wall_p95={wall["p95"]}ms')
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        return "FAIL", f"missing or invalid benchmark field {exc}"
