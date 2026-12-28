"""V4 five-layer retrieval pipeline (Layer 0..5): Policy-First, Single Daemon RPC, MMR & /compact dedup.

Pure Python stdlib (zero numpy/onnxruntime/tokenizers) so Hook CLI cold start stays <25ms.
"""

from __future__ import annotations

from memcore.timeutil import vault_clock

from memcore.privacy import privacy_policy

import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, load_config
from memcore.retrieval.bm25_fallback import fallback_bm25_policy, local_bm25_query, scoped_bm25_query
from memcore.retrieval.daemon_admission import has_anchor
from memcore.retrieval.hook_recall import run_session_hook_recall_v4
from memcore.retrieval.bm25_fallback import with_replacements, supported_candidates
from memcore.retrieval.visibility import current_candidates, in_scope, synchronized, verified_hook_hits
from memcore.retrieval.client import retrieve_via_daemon, daemon_timeout, daemon_protocol_mismatch
from memcore.retrieval.policy import build_policy_context
from memcore.retrieval.postprocess import (
    apply_mmr,
    format_hit_preserving_inference,
    format_recall_block_v4,
    render_recall_block,
    parse_injected_window,
    parse_sliding_entities,
    update_injected_window,
    update_sliding_entities,
)
from memcore.retrieval.tokenizer import (
    extract_clean_query,
    select_query_tokens,
    skip_query_reason,
)
from memcore.state.entities import EntityRegistry
from memcore.storage.index_db import open_index_ro


def load_entity_registry(paths: VaultPaths) -> EntityRegistry | None:
    ent_file = paths.state_dir / "entities.json"
    if not ent_file.is_file():
        return None
    try:
        return EntityRegistry.from_file(ent_file)
    except Exception:
        return None


@vault_clock
def retrieve_v4(
    query: str,
    profile_dir: Path | str | None = None,
    workspace_paths: Sequence[str] = (),
    sliding_entities: Sequence[str] = (),
    top_k: int | None = None,
    use_daemon: bool = True,
    use_reranker: bool | None = None,
    sock_path: Path | None = None,
    exclude_ids: set[str] | None = None,
    timeout: float | None = None,
    registry: EntityRegistry | None = None,
    min_vec_sim: float | None = None,
    rerank_min_score: float | None = None,
    rrf_k: int | None = None,
    top_rerank: int | None = None,
    policy_query: str | None = None,
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
    retrieval_mode: str = "hook",
) -> dict[str, Any]:
    """Execute full Layer 0..5 V4 retrieval driven by `state/memcore.toml` configuration."""
    t0 = time.perf_counter()
    paths = VaultPaths.from_dir(profile_dir)
    cfg = load_config(paths)
    ret_cfg = cfg.get("retrieval") or {}
    rr_cfg = cfg.get("reranker") or {}

    eff_top_k = int(top_k) if top_k is not None else int(ret_cfg.get("top_k", 3))
    eff_timeout = float(timeout) if timeout is not None else float(ret_cfg.get("daemon_timeout_sec", 0.25))
    eff_min_vec = float(min_vec_sim) if min_vec_sim is not None else float(ret_cfg.get("min_vec_sim", 0.42))
    eff_rrf_k = int(rrf_k) if rrf_k is not None else int(ret_cfg.get("rrf_k", 60))
    eff_use_rr = bool(use_reranker) if use_reranker is not None else bool(rr_cfg.get("enabled", False))
    eff_rr_min = float(rerank_min_score) if rerank_min_score is not None else float(rr_cfg.get("min_score", 0.25))
    eff_top_rr = int(top_rerank) if top_rerank is not None else int(rr_cfg.get("top_rerank", 6))

    explicit = retrieval_mode == "explicit"
    route_k = max(60, eff_top_k * 6) if explicit else 30
    coarse_k = max(24, eff_top_k * 3) if explicit else 12
    if explicit:
        eff_min_vec = min(eff_min_vec, 0.30)
        if eff_use_rr:
            eff_top_rr = max(eff_top_rr, eff_top_k * 2)

    clean_q = extract_clean_query(query)
    clean_policy_q = extract_clean_query(policy_query) if policy_query is not None else clean_q
    if not (privacy_policy(clean_q).retrieve and privacy_policy(clean_policy_q).retrieve):
        skip_reason = "privacy"
    elif explicit:
        skip_reason = "" if clean_q and clean_policy_q else "empty"
    else:
        skip_reason = skip_query_reason(clean_policy_q, env=env, hook_payload=hook_payload)
    if skip_reason:
        return {
            "mode": "skipped", "skip_reason": skip_reason, "hits": [], "policy_pruned": 0,
            "rerank_ms": 0.0, "reranker_used": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "policy_ctx": None, "query_tokens": [], "trace": {},
        }

    reg = registry if registry is not None else load_entity_registry(paths)
    policy_ctx = build_policy_context(
        clean_policy_q,
        registry=reg, retrieval_mode=retrieval_mode,
        workspace_paths=workspace_paths,
        sliding_entities=sliding_entities,
    )

    # Layer 0 fast-exit: pure generic tech query (P=False and E=empty) -> 0 SQLite, 0 Daemon, 0 Rerank!
    if not explicit and not policy_ctx.has_personal_or_decision and not policy_ctx.matched_entities:
        return {
            "mode": "policy_short_circuit", "skip_reason": "", "hits": [], "policy_pruned": 0,
            "rerank_ms": 0.0, "reranker_used": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "policy_ctx": policy_ctx, "query_tokens": [],
            "trace": {"short_circuit": "blocked:pure_tech_howto"},
        }

    if not paths.index_db.is_file():
        return {
            "mode": "no_db", "skip_reason": "", "hits": [], "policy_pruned": 0,
            "rerank_ms": 0.0, "reranker_used": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "policy_ctx": policy_ctx, "query_tokens": [], "trace": {"cwd_unmatched": policy_ctx.cwd_unmatched},
        }

    priority_terms: list[str] = []
    if reg is not None:
        for eid in policy_ctx.matched_entities:
            spec = reg.get(eid)
            if spec:
                priority_terms.extend(spec.aliases)
                priority_terms.extend(spec.anchors)
    q_tokens = select_query_tokens(clean_q, max_tokens=32, priority_terms=priority_terms)
    excluded = exclude_ids or set()
    eff_sock = sock_path or paths.sock_path

    conn = open_index_ro(paths.index_db, timeout=max(0.2, eff_timeout), busy_ms=120)
    try:
        bm25_scores, refilled = scoped_bm25_query(conn, q_tokens, policy_ctx, reg, excluded, limit=route_k)
        d_res = None
        if use_daemon:
            p_dict = {
                "has_personal_or_decision": policy_ctx.has_personal_or_decision,
                "has_emotion_signal": policy_ctx.has_emotion_signal,
                "query_entities": list(policy_ctx.query_entities),
                "cwd_entities": list(policy_ctx.cwd_entities),
                "sliding_entities": list(policy_ctx.sliding_entities),
                "matched_entities": list(policy_ctx.matched_entities),
                "refilled_ids": refilled, "cwd_unmatched": policy_ctx.cwd_unmatched,
            }
            d_res = retrieve_via_daemon(
                retrieval_mode=retrieval_mode, vec_route_k=route_k, coarse_k=coarse_k, refilled_limit=route_k,
                query=clean_q, sock_path=eff_sock, bm25_scores=bm25_scores, policy_ctx=p_dict,
                exclude_ids=excluded, min_vec_sim=eff_min_vec, rrf_k=eff_rrf_k,
                rerank_min_score=eff_rr_min, top_rerank=eff_top_rr,
                use_reranker=eff_use_rr, timeout=eff_timeout, index_conn=conn,
            )

        if d_res is not None:
            raw_cands = list(d_res.get("candidates") or [])
            # Merge non-vector rows before MMR, including empty daemon responses.
            count = conn.execute("SELECT value FROM meta WHERE key='unembedded_active_count'").fetchone()
            extra, dropped = [], 0
            if not count or count[0] != "0" or not synchronized(paths, conn):
                extra, dropped, _ = fallback_bm25_policy(
                    conn, bm25_scores, policy_ctx, reg, excluded | {c["mem_id"] for c in raw_cands},
                    query=clean_q, missing_only=True, q_tokens=q_tokens,
                )
            candidates = raw_cands + extra
            pair_sims = d_res.get("pair_sims") or {}
            mode = "hybrid_rerank" if d_res.get("reranker_used") else "hybrid_v4"
            pruned = int(d_res.get("policy_pruned", 0)) + dropped
            trace = d_res.get("trace") or {}
            timed_out = False
        else:
            candidates, pruned, p_trace = fallback_bm25_policy(
                conn, bm25_scores, policy_ctx, reg, excluded, query=clean_q, q_tokens=q_tokens)
            mode, pair_sims = "bm25_fallback", {}
            timed_out = use_daemon and daemon_timeout.get()
            trace = {"daemon_timeout": timed_out, "bm25_hits": len(bm25_scores), "policy": p_trace}
            if use_daemon and explicit and daemon_protocol_mismatch.get():
                trace["daemon_protocol_mismatch"] = True

        candidates = [c for c in candidates if c["mem_id"] not in excluded]
        merged = with_replacements(paths, conn, candidates, clean_q, policy_ctx, reg, excluded, None)
        merged = in_scope(current_candidates(paths, conn, merged), policy_ctx)
        merged = supported_candidates(merged, clean_q, policy_ctx, reg, eff_min_vec, eff_rr_min)
        if explicit:
            if not has_anchor(merged):
                merged = []
            # Seed MMR with the strongest anchor so top-k truncation cannot orphan support.
            merged.sort(key=lambda c: (c["evidence_tier"] == "support", -c["fused"]))
        if not explicit and d_res is not None:
            primary = {c["mem_id"] for c in raw_cands}
            ranked = [c for c in merged if c["mem_id"] in primary or c.get("evidence_tier") == "replacement"]
            ranked_ids = {c["mem_id"] for c in ranked}
            supplements = [c for c in merged if c["mem_id"] not in ranked_ids]
            hits = apply_mmr(ranked, pair_sims, top_k=eff_top_k)
            if supplements and len(hits) < eff_top_k:
                hits = apply_mmr(hits + supplements, pair_sims, top_k=eff_top_k, preserve_first=max(1, len(hits)))
        else:
            hits = apply_mmr(merged, pair_sims, top_k=eff_top_k)
        if not explicit:
            hits = verified_hook_hits(paths, conn, hits)
        if policy_ctx.cwd_unmatched:
            trace["cwd_unmatched"] = True
        return {
            "mode": mode, "skip_reason": "daemon_timeout" if timed_out else "", "hits": hits,
            "policy_pruned": pruned, "rerank_ms": float((d_res or {}).get("rerank_ms", 0.0)),
            "reranker_used": bool((d_res or {}).get("reranker_used", False)),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "policy_ctx": policy_ctx, "query_tokens": q_tokens, "trace": trace,
        }
    finally:
        conn.close()


__all__ = [
    "apply_mmr",
    "format_hit_preserving_inference",
    "format_recall_block_v4",
    "load_entity_registry",
    "local_bm25_query",
    "render_recall_block",
    "parse_injected_window",
    "parse_sliding_entities",
    "retrieve_v4",
    "run_session_hook_recall_v4",
    "update_injected_window",
    "update_sliding_entities",
]
