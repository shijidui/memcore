"""Aggregate recorded rows only. Full-text use does not imply a daemon failure."""

from collections import Counter
from math import ceil


def summarize_recall(rows, days: int, p95_warn_ms: float, fb_warn: float) -> tuple[str, str]:
    active_modes = ("hybrid_v4", "hybrid_rerank", "hybrid", "bm25_fallback")
    inactive_modes = ("skipped", "policy_short_circuit", "no_db")
    counts = Counter(mode for mode, _, _ in rows)
    active = [(float(ms or 0.0), int(hits or 0)) for mode, ms, hits in rows if mode in active_modes]
    n = len(active)
    unknown = len(rows) - n - sum(counts[m] for m in inactive_modes)
    groups = " ".join(f"{m}={counts[m]}" for m in inactive_modes)
    fallback = counts["bm25_fallback"]
    msg = f"{days}d_rows={len(rows)} active={n} {groups} unknown={unknown} fallback={fallback}"
    if not n:
        return "PASS", msg + " (N/A) p50=N/A p95=N/A avg_hits=N/A active_empty=0"

    times = sorted(ms for ms, _ in active)
    p50, p95 = (times[ceil(n * p) - 1] for p in (0.50, 0.95))
    rate = fallback / n
    msg += (f" ({rate:.1%}) p50={p50:.1f}ms p95={p95:.1f}ms"
            f" avg_hits={sum(h for _, h in active) / n:.2f}"
            f" active_empty={sum(h == 0 for _, h in active)}")
    return ("WARN" if rate > fb_warn or p95 > p95_warn_ms else "PASS"), msg
