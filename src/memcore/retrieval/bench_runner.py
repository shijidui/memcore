"""Reproducible 4-quadrant retrieval benchmark harness for Apple M4 Reranker evaluation."""

from __future__ import annotations

import json
from collections import Counter
import os
import shutil
import subprocess
import sys
import tempfile
from memcore.platform.ipc import temp_ipc_dir
import time
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.retrieval.bench_perf import _pct, measure, measure_wall, workload
from memcore.retrieval.bench_gate import COUNTS, SUITE_SHA256, MIN_TRIGGERS, WALL_SAMPLES, WARMUP, suite_digest
from memcore.retrieval.client import health_via_daemon
from memcore.retrieval.pipeline import retrieve_v4, run_session_hook_recall_v4
from memcore.retrieval.tokenizer import is_worker_or_subagent, skip_query_reason
from memcore.storage.index_db import sync_index_db


def check_q3(case, hits):
    forbidden = set(case["forbid_ids"])
    leaked = [h["mem_id"] for h in hits if h["mem_id"] in forbidden
              or any(s in h["text"] for s in case.get("forbid_substr", ()))]
    missing = sorted(set(case.get("expect_ids", ())) - {h["mem_id"] for h in hits})
    return leaked, missing


def _dir_size_mb(path: Path | None) -> float:
    if path is None or not path.exists():
        return 0.0
    if path.is_file():
        return round(path.stat().st_size / (1024 * 1024), 2)
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return round(total / (1024 * 1024), 2)


def _pid_rss_mb(pid: int) -> float:
    if os.name == "nt" or not shutil.which("ps"):
        return 0.0
    try:
        out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
        return round(int(out) / 1024.0, 2)
    except Exception:
        return 0.0


def _match_expected_strict(hits: list[dict[str, Any]], expected_ids: list[str]) -> int:
    """Strict mem_id-only rank scorer (returns 1-based rank of first exact mem_id match, else 0)."""
    target_set = set(expected_ids)
    if not target_set:
        return 0
    for rank, h in enumerate(hits, 1):
        if str(h.get("mem_id") or "") in target_set:
            return rank
    return 0


def run_retrieval_benchmark(
    bench_file: Path,
    demo_vault: Path,
    model_dir: Path,
    reranker_dir: Path | None = None,
    reranker_provider: str = "CPUExecutionProvider",
    reranker_max_length: int = 256,
    reranker_intra_threads: int = 4,
    top_rerank: int = 6,
    rrf_k: int = 60,
    rerank_min_score: float = 0.25,
    min_rerank_triggers: int = MIN_TRIGGERS,
    max_attempts: int = 200,
    warmup: int = WARMUP,
    wall_samples: int = WALL_SAMPLES,
) -> dict[str, Any]:
    """Run all 4 quadrants of `retrieval_bench.json` against an isolated sandbox Daemon."""
    bench = json.loads(bench_file.read_text(encoding="utf-8"))
    q1_cases: list[dict[str, Any]] = bench.get("q1_positive") or []
    q2_cases: list[dict[str, Any]] = bench.get("q2_hard_negative") or []
    q3_cases: list[dict[str, Any]] = bench.get("q3_bitemporal") or []
    q4_cases: list[dict[str, Any]] = bench.get("q4_skip_and_compact") or []

    if suite_digest(bench) != SUITE_SHA256:
        raise ValueError("Expected the frozen 76-case benchmark and its exact assertions")
    from memcore.ops.launchd import installed_runtime
    installed = installed_runtime()
    src_dir = Path(__file__).resolve().parents[2]
    use_rr = reranker_dir is not None

    with tempfile.TemporaryDirectory(prefix="mc_b_", dir=temp_ipc_dir()) as tmp:
        paths = VaultPaths.from_dir(tmp)
        shutil.copytree(demo_vault / "observations", paths.observations_dir)
        paths.state_dir.mkdir(parents=True, exist_ok=True)
        paths.index_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(demo_vault / "state" / "entities.json", paths.state_dir / "entities.json")
        sock = paths.sock_path

        cmd = [
            sys.executable, *(["-I"] if installed else []), "-B", "-m", "memcore.cli", "daemon",
            "--vault", str(paths.root),
            "--model-dir", str(model_dir),
            "--sock", str(sock),
        ]
        if reranker_dir is not None:
            cmd.extend([
                "--reranker-dir", str(reranker_dir),
                "--reranker-provider", reranker_provider,
                "--reranker-max-length", str(reranker_max_length),
                "--reranker-intra-threads", str(reranker_intra_threads),
            ])

        env = dict(os.environ)
        if installed:
            env.pop("PYTHONPATH", None)
        else:
            env["PYTHONPATH"] = str(src_dir)
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            h0 = None
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    err_txt = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(f"Benchmark daemon failed to start: {err_txt}")
                h0 = health_via_daemon(sock, timeout=0.5)
                if h0 and h0.get("ok"):
                    break
                time.sleep(0.1)
            if not h0:
                raise RuntimeError("Timed out waiting for benchmark daemon")

            sync_info = sync_index_db(paths, use_daemon=True, sock_path=sock)
            # Trigger one health check so daemon loads index.rev=1 into RAM before RSS read
            health_via_daemon(sock, timeout=1.0)
            rss_mb = _pid_rss_mb(proc.pid)

            modes = Counter()
            failures: list[dict[str, Any]] = []

            # Quadrant 1: Positive Recall@3 & MRR
            q1_hits = 0
            rr_sum = 0.0
            for c in q1_cases:
                ws = [c["cwd"]] if c.get("cwd") else []
                res = retrieve_v4(
                    query=c["query"], profile_dir=paths.root, workspace_paths=ws,
                    sliding_entities=c.get("sliding_entities") or (), top_k=3,
                    use_daemon=True, use_reranker=use_rr, sock_path=sock,
                    rrf_k=rrf_k, rerank_min_score=rerank_min_score, top_rerank=top_rerank, timeout=2.0,
                )
                modes[res["mode"]] += 1

                hits = res["hits"]
                forbid_types = set(c.get("forbid_types") or [])
                bad_type = [h["memory_type"] for h in hits if h.get("memory_type") in forbid_types]
                rank = _match_expected_strict(hits, c.get("expect_ids") or [])
                if rank > 0 and not bad_type:
                    q1_hits += 1
                    rr_sum += 1.0 / rank
                else:
                    failures.append({"quadrant": "Q1", "name": c["name"], "mode": res["mode"], "got": [h["mem_id"] for h in hits], "bad_type": bad_type})

            # Quadrant 2: Hard Negatives (FPR)
            q2_fp = 0
            for c in q2_cases:
                ws = [c["cwd"]] if c.get("cwd") else []
                res = retrieve_v4(
                    query=c["query"], profile_dir=paths.root, workspace_paths=ws,
                    top_k=3, use_daemon=True, use_reranker=use_rr, sock_path=sock,
                    rrf_k=rrf_k, rerank_min_score=rerank_min_score, top_rerank=top_rerank, timeout=2.0,
                )
                modes[res["mode"]] += 1

                hits = res["hits"]
                forbid_types = set(c.get("forbid_types") or [])
                forbid_ents = set(c.get("forbid_entities") or [])
                if forbid_types or forbid_ents:
                    leaked = [
                        h["mem_id"] for h in hits
                        if h.get("memory_type") in forbid_types or bool(set(h.get("entity_ids") or []) & forbid_ents)
                    ]
                    is_fp = bool(leaked)
                else:
                    is_fp = len(hits) > 0
                if is_fp:
                    q2_fp += 1
                    failures.append({"quadrant": "Q2", "name": c["name"], "got": [(h["mem_id"], h["memory_type"], h["fused"]) for h in hits]})

            # Quadrant 3: Bi-temporal Exclusion (superseded/retracted/expired leakage = 0%)
            q3_leaks = q3_positive = q3_current = 0
            for c in q3_cases:
                ws = [c["cwd"]] if c.get("cwd") else []
                res = retrieve_v4(
                    query=c["query"], profile_dir=paths.root, workspace_paths=ws,
                    top_k=3, use_daemon=True, use_reranker=use_rr, sock_path=sock,
                    rrf_k=rrf_k, rerank_min_score=rerank_min_score, top_rerank=top_rerank, timeout=2.0,
                )
                modes[res["mode"]] += 1
                leaked, missing = check_q3(c, res["hits"])
                q3_leaks += int(bool(leaked))
                if c.get("expect_ids"):
                    q3_positive += 1
                    q3_current += int(not missing)
                if leaked or missing:
                    failures.append({"quadrant": "Q3", "name": c["name"], "leaked": leaked, "missing": missing})

            # Quadrant 4: Skip, Main-session preservation & /compact sliding-window recovery
            q4_pass = 0
            for c in q4_cases:
                kind = c["kind"]
                ok = False
                if kind == "skip":
                    reason = skip_query_reason(c["query"], env=c.get("env") or {}, hook_payload=c.get("hook_payload") or {})
                    ok = bool(reason) and (not c.get("expect_reason") or reason == c["expect_reason"])
                elif kind == "main_session_keep":
                    ok = not is_worker_or_subagent(c["query"], env=c.get("env") or {}, hook_payload=c.get("hook_payload") or {})
                elif kind == "compact_window":
                    conv = f"claude:q4-{c['name']}"
                    base_ts = 1_766_000_000.0
                    b1 = run_session_hook_recall_v4(
                        conv, c["query"], workspace_paths=[c["cwd"]] if c.get("cwd") else [],
                        use_daemon=True, use_reranker=use_rr, profile_dir=paths.root, sock_path=sock, now_ts=base_ts,
                    )
                    # Turn +2 within 2 minutes -> suppressed
                    b2 = run_session_hook_recall_v4(
                        conv, c["query_followup"], workspace_paths=[c["cwd"]] if c.get("cwd") else [],
                        use_daemon=True, use_reranker=use_rr, profile_dir=paths.root, sock_path=sock, now_ts=base_ts + 120.0,
                    )
                    # Unlock by >= 30min OR >= 8 turns
                    if c.get("unlock_by") == "time":
                        b3 = run_session_hook_recall_v4(
                            conv, c["query_after_compact"], workspace_paths=[c["cwd"]] if c.get("cwd") else [],
                            use_daemon=True, use_reranker=use_rr, profile_dir=paths.root, sock_path=sock, now_ts=base_ts + 2000.0,
                        )
                    else:
                        for step in range(2, 10):
                            run_session_hook_recall_v4(
                                conv, f"关于第{step}个通用无关话题的普通提问占位句子",
                                use_daemon=True, use_reranker=use_rr, profile_dir=paths.root, sock_path=sock, now_ts=base_ts + step * 30.0,
                            )
                        b3 = run_session_hook_recall_v4(
                            conv, c["query_after_compact"], workspace_paths=[c["cwd"]] if c.get("cwd") else [],
                            use_daemon=True, use_reranker=use_rr, profile_dir=paths.root, sock_path=sock, now_ts=base_ts + 400.0,
                        )
                    sub = c["expect_substr"]
                    ok = (sub in b1) and (sub not in b2) and (sub in b3)
                if ok:
                    q4_pass += 1
                else:
                    failures.append({"quadrant": "Q4", "name": c["name"], "kind": kind})

            cases = workload(q1_cases)
            perf = measure(cases, paths, use_rr, min_rerank_triggers, max_attempts, warmup,
                           rrf_k=rrf_k, rerank_min_score=rerank_min_score, top_rerank=top_rerank)
            (paths.state_dir / "memcore.toml").write_text(
                f"[retrieval]\ntop_k = 3\nrrf_k = {rrf_k}\ndaemon_timeout_sec = 2.0\n\n"
                f"[reranker]\nenabled = {'true' if use_rr else 'false'}\n"
                f"max_length = {reranker_max_length}\nintra_threads = {reranker_intra_threads}\n"
                f"top_rerank = {top_rerank}\nmin_score = {rerank_min_score}\n",
                encoding="utf-8",
            )
            wall = measure_wall(cases, paths, env, wall_samples)
            rss_after_mb = _pid_rss_mb(proc.pid)
            return {
                "group": reranker_dir.name if reranker_dir else "group0_no_reranker",
                "provider": reranker_provider if reranker_dir else "none",
                "reranker_max_length": reranker_max_length if reranker_dir else 0,
                "reranker_intra_threads": reranker_intra_threads if reranker_dir else 0,
                "top_rerank": top_rerank,
                "rrf_k": rrf_k,
                "embedder_disk_mb": _dir_size_mb(model_dir),
                "reranker_disk_mb": _dir_size_mb(reranker_dir),
                "daemon_rss_mb": max(rss_mb, rss_after_mb),
                "indexed_chunks": sync_info,
                "total_cases": len(q1_cases) + len(q2_cases) + len(q3_cases) + len(q4_cases),
                "q1_recall_at_3": round(q1_hits / max(len(q1_cases), 1), 4),
                "q1_hits": f"{q1_hits}/{len(q1_cases)}",
                "q1_mrr": round(rr_sum / max(len(q1_cases), 1), 4),
                "q2_fpr": round(q2_fp / max(len(q2_cases), 1), 4),
                "q2_fp_count": f"{q2_fp}/{len(q2_cases)}",
                "q3_leak_rate": round(q3_leaks / max(len(q3_cases), 1), 4),
                "q3_leaks": f"{q3_leaks}/{len(q3_cases)}",
                "q4_accuracy": round(q4_pass / max(len(q4_cases), 1), 4),
                "q4_passed": f"{q4_pass}/{len(q4_cases)}",
                "suite_sha256": suite_digest(bench),
                "case_counts": {k: len(bench[k]) for k in COUNTS},
                "correctness_modes": dict(modes),
                "q3_current": f"{q3_current}/{q3_positive}",
                "reranker_requested": use_rr,
                "reranker_loaded": h0.get("reranker"),
                "hook_wall_ms": wall,
                **perf,
                "failures": failures,
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
