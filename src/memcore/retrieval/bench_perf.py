"""Fixed workload, independent of the correctness pass and its denominators."""
from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing

from memcore.config import connect_sqlite_ro
from memcore.retrieval.pipeline import retrieve_v4

from memcore.retrieval.bench_gate import HARD_CASES


def _pct(values, p):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def stats(values):
    return dict(n=len(values), p50=_pct(values, .50), p95=_pct(values, .95), max=_pct(values, 1))


def workload(cases):
    by_name = {c["name"]: c for c in cases}
    return [by_name[k] for k in HARD_CASES]


def measure(cases, paths, use_rr, min_triggers, max_attempts, warmup, **kwargs):
    samples, triggered, rerank = [], [], []
    modes, warm_modes = Counter(), Counter()
    timeouts = warm_timeouts = 0
    for i in range(-warmup, max_attempts):
        c = cases[i % len(cases)]
        start = time.perf_counter()
        res = retrieve_v4(query=c["query"], profile_dir=paths.root,
                          workspace_paths=[c["cwd"]] if c.get("cwd") else [],
                          use_daemon=True, use_reranker=use_rr, timeout=2.0, **kwargs)
        ms = (time.perf_counter() - start) * 1000
        mode = res["mode"]
        if i < 0:
            warm_modes[mode] += 1
            warm_timeouts += int(bool(res.get("trace", {}).get("daemon_timeout")))
            continue
        samples.append(ms)
        modes[mode] += 1
        timeouts += int(bool(res.get("trace", {}).get("daemon_timeout")))
        if res.get("reranker_used") and mode == "hybrid_rerank":
            triggered.append(ms)
            rerank.append(res["rerank_ms"])
        if (len(triggered) if use_rr else len(samples)) >= min_triggers:
            break
    return {
        "performance": dict(hard_cases=list(HARD_CASES), min_rerank_triggers=min_triggers,
                            max_attempts=max_attempts, warmup=warmup, warmup_modes=dict(warm_modes),
                            warmup_timeouts=warm_timeouts),
        "all_active_in_proc_ms": dict(stats(samples), modes=dict(modes), timeouts=timeouts),
        "rerank_triggered": dict(n=len(triggered), rerank_p50_ms=_pct(rerank, .5),
                                 rerank_p95_ms=_pct(rerank, .95), in_proc_p50_ms=_pct(triggered, .5),
                                 in_proc_p95_ms=_pct(triggered, .95)),
    }


def measure_wall(cases, paths, env, count):
    from memcore.ops.launchd import installed_runtime
    flags = ["-I"] if installed_runtime() else []
    samples, timeouts, errors = [], 0, 0
    # Only count the isolated Hook processes, excluding Q4's earlier recall records.
    with closing(connect_sqlite_ro(paths.runtime_db)) as conn:
        last = conn.execute("SELECT COALESCE(MAX(id),0) FROM recall_logs").fetchone()[0]
    for i in range(count):
        c = cases[i % len(cases)]
        payload = json.dumps(dict(session_id=f"wall-{i}", cwd=c.get("cwd") or "/workspace/other",
                                  prompt=c["query"]), ensure_ascii=False)
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                [sys.executable, *flags, "-B", "-m", "memcore.cli", "hook", "--client", "claude",
                 "--event", "UserPromptSubmit", "--vault", str(paths.root)],
                input=payload, env=env, capture_output=True, text=True, timeout=5)
            errors += int(proc.returncode != 0)
        except subprocess.TimeoutExpired:
            timeouts += 1
        samples.append((time.perf_counter() - start) * 1000)
    with closing(connect_sqlite_ro(paths.runtime_db)) as conn:
        modes = dict(conn.execute("SELECT mode,count(*) FROM recall_logs WHERE client='claude' "
                                  "AND id>? GROUP BY mode", (last,)))
        timeouts += conn.execute("SELECT count(*) FROM recall_logs WHERE id>? AND skip_reason='daemon_timeout'",
                                 (last,)).fetchone()[0]
    return dict(stats(samples), modes=modes, timeouts=timeouts, errors=errors)
