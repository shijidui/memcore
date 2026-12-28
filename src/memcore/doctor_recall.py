"""Aggregate recorded rows only. Full-text use does not imply a daemon failure."""

from collections import Counter
from datetime import datetime, timedelta
from math import ceil


def _percentile(sorted_ms, p: float) -> float:
    return sorted_ms[ceil(len(sorted_ms) * p) - 1]


def summarize_recall(rows, days: int, p95_warn_ms: float, fb_warn: float, recent: str | None = None) -> tuple[str, str]:
    active_modes = ("hybrid_v4", "hybrid_rerank", "hybrid", "bm25_fallback")
    inactive_modes = ("skipped", "policy_short_circuit", "no_db")
    counts = Counter(mode for mode, *_ in rows)
    active = [(float(ms or 0.0), int(hits or 0)) for mode, ms, hits, *_ in rows if mode in active_modes]
    n = len(active)
    unknown = len(rows) - n - sum(counts[m] for m in inactive_modes)
    groups = " ".join(f"{m}={counts[m]}" for m in inactive_modes)
    fallback = counts["bm25_fallback"]
    msg = f"{days}d_rows={len(rows)} active={n} {groups} unknown={unknown} fallback={fallback}"
    if not n:
        return "PASS", msg + " (N/A) p50=N/A p95=N/A avg_hits=N/A active_empty=0"

    times = sorted(ms for ms, _ in active)
    p50, p95 = (_percentile(times, p) for p in (0.50, 0.95))
    rate = fallback / n
    msg += (f" ({rate:.1%}) p50={p50:.1f}ms p95={p95:.1f}ms"
            f" avg_hits={sum(h for _, h in active) / n:.2f}"
            f" active_empty={sum(h == 0 for _, h in active)}")
    warn = rate > fb_warn or p95 > p95_warn_ms
    if warn and days > 1 and recent is not None:
        # Compare the same snapshot without changing the full-window verdict.
        subset = [
            (mode, float(ms or 0.0))
            for mode, ms, _, ts in rows
            if mode in active_modes and ts is not None and str(ts) >= recent
        ]
        times = sorted(ms for _, ms in subset)
        tail = f"{_percentile(times, 0.95):.1f}ms" if times else "N/A"
        msg += f" recent_1d_active={len(times)} recent_1d_p95={tail}"
        msg += f" recent_1d_fallback={sum(mode == 'bm25_fallback' for mode, _ in subset)}"
    return ("WARN" if warn else "PASS"), msg


def summarize_hook_errors(conn, now: datetime, days: int) -> tuple[str, str]:
    bounds = tuple(t.strftime("%Y-%m-%d %H:%M:%S") for t in (now - timedelta(days=1), now - timedelta(days=days), now))
    rows = conn.execute(
        "SELECT client, error_type, count(*), sum(ts >= ?) FROM hook_errors "
        "WHERE ts BETWEEN ? AND ? GROUP BY client, error_type ORDER BY count(*) DESC",
        bounds,
    ).fetchall()
    total = sum(int(r[2] or 0) for r in rows)
    if not total:
        return "PASS", f"{days}d_errors=0"
    top = ", ".join(f"{r[0] or '?'}:{r[1]}x{int(r[2] or 0)}" for r in rows[:4])
    msg = f"{days}d_errors={total} ({top})"
    if days > 1:
        msg += f" recent_1d_errors={sum(int(r[3] or 0) for r in rows)}"
    return "WARN", msg
