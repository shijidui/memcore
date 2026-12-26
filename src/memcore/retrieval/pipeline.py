"""V4 five-layer retrieval pipeline (Layer 0..5): Policy-First, Single Daemon RPC, MMR & /compact dedup.

Pure Python stdlib (zero numpy/onnxruntime/tokenizers) so Hook CLI cold start stays <25ms.
"""

from __future__ import annotations

from memcore.timeutil import vault_clock

from memcore.privacy import privacy_policy

import hashlib
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, load_config
from memcore.retrieval.bm25_fallback import fallback_bm25_policy, local_bm25_query, scoped_bm25_query, topic_evidence
from memcore.retrieval.bm25_fallback import with_replacements, supported_candidates
from memcore.retrieval.visibility import current_candidates, in_scope, safe_anchor, synchronized
from memcore.retrieval.client import retrieve_via_daemon, daemon_timeout
from memcore.retrieval.policy import PolicyContext, build_policy_context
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
    ANAPHORA_RE,
    build_contextual_query,
    extract_clean_query,
    is_worker_or_subagent,
    select_query_tokens,
    tokenize_for_fts,
    skip_query_reason,
)
from memcore.state.entities import EntityRegistry
from memcore.storage.index_db import open_index_ro
from memcore.storage.runtime_db import RuntimeSession


def load_entity_registry(paths: VaultPaths) -> EntityRegistry | None:
    ent_file = paths.state_dir / "entities.json"
    if not ent_file.is_file():
        return None
    try:
        return EntityRegistry.from_file(ent_file)
    except Exception:
        return None


def _is_short_anaphora(text: str) -> bool:
    return len(re.sub(r"\s+", "", text or "")) <= 32 and bool(ANAPHORA_RE.search(text or ""))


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

    clean_q = extract_clean_query(query)
    clean_policy_q = extract_clean_query(policy_query) if policy_query is not None else clean_q
    skip_reason = (
        "privacy"
        if not (privacy_policy(clean_q).retrieve and privacy_policy(clean_policy_q).retrieve)
        else skip_query_reason(clean_policy_q, env=env, hook_payload=hook_payload)
    )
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
        registry=reg,
        workspace_paths=workspace_paths,
        sliding_entities=sliding_entities,
    )

    # Layer 0 fast-exit: pure generic tech query (P=False and E=empty) -> 0 SQLite, 0 Daemon, 0 Rerank!
    if not policy_ctx.has_personal_or_decision and not policy_ctx.matched_entities:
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
            "policy_ctx": policy_ctx, "query_tokens": [], "trace": {},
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
        bm25_scores, refilled = scoped_bm25_query(conn, q_tokens, policy_ctx, reg, excluded)
        d_res = None
        if use_daemon:
            p_dict = {
                "has_personal_or_decision": policy_ctx.has_personal_or_decision,
                "has_emotion_signal": policy_ctx.has_emotion_signal,
                "query_entities": list(policy_ctx.query_entities),
                "cwd_entities": list(policy_ctx.cwd_entities),
                "sliding_entities": list(policy_ctx.sliding_entities),
                "matched_entities": list(policy_ctx.matched_entities),
                "refilled_ids": refilled,
            }
            d_res = retrieve_via_daemon(
                query=clean_q, sock_path=eff_sock, bm25_scores=bm25_scores, policy_ctx=p_dict,
                exclude_ids=excluded, min_vec_sim=eff_min_vec, rrf_k=eff_rrf_k,
                rerank_min_score=eff_rr_min, top_rerank=eff_top_rr,
                use_reranker=eff_use_rr, timeout=eff_timeout, index_conn=conn,
            )

        if d_res is not None:
            raw_cands = list(d_res.get("candidates") or [])
            # Merge non-vector rows before MMR, including empty daemon responses.
            extra, dropped, _ = fallback_bm25_policy(
                conn, bm25_scores, policy_ctx, reg, excluded | {c["mem_id"] for c in raw_cands}, query=clean_q, missing_only=True
            )
            merged = in_scope(current_candidates(paths, conn, raw_cands + extra), policy_ctx)
            merged = supported_candidates(merged, clean_q, policy_ctx, reg, eff_min_vec, eff_rr_min)
            primary = {c["mem_id"] for c in raw_cands}
            ranked = [c for c in merged if c["mem_id"] in primary and c["mem_id"] not in excluded]
            supplements = [c for c in merged if c["mem_id"] not in primary]
            pair_sims = d_res.get("pair_sims") or {}
            hits = apply_mmr(ranked, pair_sims, top_k=eff_top_k)
            if supplements and len(hits) < eff_top_k:
                hits = apply_mmr(hits + supplements, pair_sims, top_k=eff_top_k, preserve_first=max(1, len(hits)))
            hits = with_replacements(paths, conn, hits, clean_q, policy_ctx, reg, excluded, eff_top_k)
            mode = "hybrid_rerank" if d_res.get("reranker_used") else "hybrid_v4"
            return {
                "mode": mode, "skip_reason": "", "hits": hits,
                "policy_pruned": int(d_res.get("policy_pruned", 0)) + dropped,
                "rerank_ms": float(d_res.get("rerank_ms", 0.0)),
                "reranker_used": bool(d_res.get("reranker_used", False)),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "policy_ctx": policy_ctx, "query_tokens": q_tokens,
                "trace": d_res.get("trace") or {},
            }

        fb_cands, pruned, p_trace = fallback_bm25_policy(conn, bm25_scores, policy_ctx, reg, excluded, query=clean_q)
        if not synchronized(paths, conn):
            fb_cands = []
        hits = apply_mmr(in_scope(fb_cands, policy_ctx), {}, top_k=eff_top_k, lam=0.75)
        hits = with_replacements(paths, conn, hits, clean_q, policy_ctx, reg, excluded, eff_top_k)
        timed_out = use_daemon and daemon_timeout.get()
        return {
            "mode": "bm25_fallback", "skip_reason": "daemon_timeout" if timed_out else "", "hits": hits, "policy_pruned": pruned,
            "rerank_ms": 0.0, "reranker_used": False,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "policy_ctx": policy_ctx, "query_tokens": q_tokens,
            "trace": {"daemon_timeout": timed_out, "bm25_hits": len(bm25_scores), "policy": p_trace},
        }
    finally:
        conn.close()


@vault_clock
def run_session_hook_recall_v4(
    conversation_id: str,
    raw_user_input: str,
    workspace_paths: Sequence[str] = (),
    top_k: int | None = None,
    timeout: float | None = None,
    use_daemon: bool = True,
    use_reranker: bool | None = None,
    profile_dir: Path | str | None = None,
    sock_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
    client: str = "",
    now_ts: float | None = None,
) -> str:
    """V4 session-aware hook recall with <=2 SQLite connects, rolling topic_anchor & /compact dedup."""
    t0 = time.perf_counter()
    if not raw_user_input or not raw_user_input.strip() or not privacy_policy(raw_user_input).retrieve:
        return ""
    paths = VaultPaths.from_dir(profile_dir)
    if not paths.index_db.is_file():
        return ""

    cfg = load_config(paths)
    ret_cfg = cfg.get("retrieval") or {}
    win_minutes = int(ret_cfg.get("dedup_window_minutes", 30))
    win_turns = int(ret_cfg.get("dedup_window_turns", 8))

    cur_ts = time.time() if now_ts is None else float(now_ts)
    conv_id = (conversation_id or "").strip()
    eff_client = client or (conv_id.split(":", 1)[0].strip().lower() if ":" in conv_id else "")

    with RuntimeSession(paths.runtime_db, timeout=0.25, busy_ms=120) as rt:
        if is_worker_or_subagent(raw_user_input, env=env, hook_payload=hook_payload):
            rt.insert_recall_log("skipped", "worker", (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client)
            rt.commit()
            return ""

        clean_q = extract_clean_query(raw_user_input)
        reason = skip_query_reason(clean_q, env=env, hook_payload=hook_payload)
        if reason:
            rt.insert_recall_log("skipped", reason, (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client)
            rt.commit()
            return ""

        input_hash = hashlib.sha256(clean_q.encode("utf-8")).hexdigest()
        turn_seq, topic_anchor = 1, ""
        window_map: dict[str, list[Any]] = {}
        suppressed_ids: set[str] = set()
        slide_hist: list[list[str]] = []
        slide_flat: list[str] = []

        if conv_id:
            prev = rt.get_dedup(conv_id)
            if prev:
                if prev["last_input_hash"] == input_hash and 0 <= cur_ts - prev["updated_at"] < win_minutes * 60:
                    rt.insert_recall_log(
                        "skipped", "duplicate_input", (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client
                    )
                    rt.commit()
                    return ""
                turn_seq = prev["turn_seq"] + 1
                if not 0 <= cur_ts - prev["updated_at"] < win_minutes * 60:
                    prev["topic_anchor"] = ""
                    prev["sliding_entities_json"] = "[]"
                    prev["injected_window_json"] = "{}"
                topic_anchor = safe_anchor(prev["topic_anchor"])
                window_map, suppressed_ids = parse_injected_window(
                    prev["injected_window_json"], cur_ts, turn_seq,
                    window_minutes=win_minutes, window_turns=win_turns,
                )
                slide_hist, slide_flat = parse_sliding_entities(prev["sliding_entities_json"])

        # Expand retrieval & policy signals with recent topic_anchor ONLY for short anaphora queries.
        is_anaph = _is_short_anaphora(clean_q) and bool(topic_anchor)
        eff_q = build_contextual_query(clean_q, topic_anchor) if is_anaph else clean_q
        res = retrieve_v4(
            query=eff_q, policy_query=eff_q if is_anaph else clean_q, profile_dir=paths.root,
            workspace_paths=workspace_paths, sliding_entities=slide_flat, top_k=top_k, use_daemon=use_daemon,
            use_reranker=use_reranker, sock_path=sock_path, exclude_ids=suppressed_ids,
            timeout=timeout, env=env, hook_payload=hook_payload,
        )
        hits: list[dict[str, Any]] = res["hits"]
        pctx: PolicyContext | None = res["policy_ctx"]
        cur_ents = list(pctx.query_entities) + list(pctx.cwd_entities) if pctx is not None else []
        cwd_matched = bool(pctx and pctx.cwd_entities)

        # Rolling topic_anchor: update whenever a substantive non-anaphora query (>=10 non-ws chars) arrives
        nonws_len = len(re.sub(r"\s+", "", clean_q))
        if (nonws_len >= 10 and not _is_short_anaphora(clean_q)) or not topic_anchor:
            topic_anchor = safe_anchor(clean_q)

        block, shown = render_recall_block(hits)
        hits = [h for h in hits if h["mem_id"] in shown]
        if conv_id:
            new_win_json = update_injected_window(window_map, shown, cur_ts, turn_seq)
            new_slide_json = update_sliding_entities(slide_hist, cur_ents, window=3)
            rt.upsert_dedup(
                conversation_id=conv_id, turn_seq=turn_seq, last_input_hash=input_hash,
                topic_anchor=topic_anchor, injected_ids=",".join(shown),
                sliding_entities_json=new_slide_json, injected_window_json=new_win_json, updated_at=cur_ts,
            )

        rt.insert_recall_log(
            mode=res["mode"], skip_reason=res["skip_reason"],
            elapsed_ms=(time.perf_counter() - t0) * 1000.0, hit_count=len(hits),
            hit_ids=",".join(h["mem_id"] for h in hits),
            top_fused=max((float(h["fused"]) for h in hits), default=0.0),
            client=eff_client, cwd_matched=cwd_matched,
            policy_pruned=int(res["policy_pruned"]), rerank_ms=float(res["rerank_ms"]),
        )
        rt.commit()
        return block


__all__ = [
    "apply_mmr",
    "format_hit_preserving_inference",
    "format_recall_block_v4",
    "load_entity_registry",
    "parse_injected_window",
    "parse_sliding_entities",
    "retrieve_v4",
    "run_session_hook_recall_v4",
    "update_injected_window",
    "update_sliding_entities",
]
