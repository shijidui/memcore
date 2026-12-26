"""Complete synthetic PASS record for negative contract tests."""
from memcore.retrieval.bench_gate import COUNTS, SUITE_SHA256, HARD_CASES


def passing_bench(rr=False):
    mode = "hybrid_rerank" if rr else "hybrid_v4"
    return {
        "group": "test-reranker" if rr else "group0_no_reranker",
        "reranker_requested": rr, "reranker_loaded": "test" if rr else None,
        "suite_sha256": SUITE_SHA256, "case_counts": dict(COUNTS), "total_cases": 76,
        "correctness_modes": {mode: 44, "policy_short_circuit": 18},
        "q1_recall_at_3": 1.0, "q1_hits": "26/26", "q1_mrr": 0.98,
        "q2_fpr": 0.0, "q2_fp_count": "0/24",
        "q3_leak_rate": 0.0, "q3_leaks": "0/12", "q3_current": "6/6",
        "q4_accuracy": 1.0, "q4_passed": "14/14",
        "performance": dict(hard_cases=list(HARD_CASES), min_rerank_triggers=100,
                            max_attempts=200, warmup=4, warmup_modes={mode: 4}, warmup_timeouts=0),
        "all_active_in_proc_ms": dict(n=100, p50=3.2, p95=5, max=7, modes={mode: 100}, timeouts=0),
        "hook_wall_ms": dict(n=24, p50=60, p95=70.1, max=80, modes={mode: 24}, timeouts=0, errors=0),
        "rerank_triggered": dict(n=100 if rr else 0, rerank_p50_ms=2 if rr else None,
                                 rerank_p95_ms=3 if rr else None, in_proc_p50_ms=4 if rr else None,
                                 in_proc_p95_ms=5 if rr else None),
        "failures": [],
    }
