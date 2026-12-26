"""Server-side single-RPC five-layer retrieval funnel (Policy Mask -> 3-Route RRF -> Z-Score / Rerank).

  1. Compute full-corpus Bayesian-shrunk background similarity stats (`mu`, `sigma`).
  2. Apply 2D Policy Mask across ALL active chunks BEFORE Top-30 / RRF Top-12 (0 slot stealing!).
     Short-circuits with `rerank_ms=0.0` if 0 chunks are policy-allowed.
  3. Three-route Top-30 (Bi-Encoder, BM25, Entity) -> Strict RRF Top-12.
  4. Cross-Encoder Rerank on surviving Top-`top_rerank` (default 6) OR Bayesian-shrunk Z-Score admission.
"""

from __future__ import annotations

from memcore.timeutil import now_local

import time
from typing import Any

import numpy as np

from memcore.retrieval.policy import PolicyContext, PolicyDecision, evaluate_candidate_policy
from memcore.state.entities import EntityRegistry

from memcore.retrieval.daemon_stats import _bayesian_bg_stats, _strict_rrf_ranks


def run_daemon_retrieve(
    matrix: np.ndarray,
    meta: list[dict[str, Any]],
    id_to_idx: dict[str, int],
    query: str,
    q_vec: np.ndarray,
    bm25_scores: dict[str, tuple[float, int]],
    policy_ctx: PolicyContext,
    registry: EntityRegistry | None = None,
    reranker: Any | None = None,
    exclude_ids: set[str] | None = None,
    min_vec_sim: float = 0.42,
    rrf_k: int = 60,
    rerank_min_score: float = 0.25,
    top_rerank: int = 6,
) -> dict[str, Any]:
    total = int(matrix.shape[0])
    if total == 0:
        return {
            "total_chunks": 0,
            "candidates": [],
            "pair_sims": {},
            "policy_pruned": 0,
            "rerank_ms": 0.0,
            "reranker_used": False,
            "trace": {"vec_hits": 0, "bm25_hits": len(bm25_scores), "entity_hits": 0, "rrf_top12": [], "policy": []},
        }

    excluded = exclude_ids or set()
    sims = matrix @ q_vec.reshape(-1)
    bg_mu, bg_sigma = _bayesian_bg_stats(sims)

    # Pre-RRF 2D Policy Mask over ALL active chunks (prevents disallowed chunks stealing Top-12 slots!)
    today_d = now_local().date()
    allowed_decisions: dict[str, PolicyDecision] = {}
    allowed_idx_list: list[int] = []
    policy_pruned = 0

    for idx_i, item in enumerate(meta):
        mid = item["mem_id"]
        if mid in excluded:
            continue
        dec = evaluate_candidate_policy(
            memory_type=item["memory_type"],
            cand_entity_ids=item["entity_ids"],
            doc_date=item["doc_date"],
            policy_ctx=policy_ctx,
            searchable_text=item["searchable_text"],
            registry=registry,
            today=today_d,
        )
        if dec.allowed:
            allowed_decisions[mid] = dec
            allowed_idx_list.append(idx_i)
        else:
            policy_pruned += 1

    # Short-circuit: 0 policy-allowed chunks -> 0 RRF, 0 Cross-Encoder inference calls!
    if not allowed_idx_list:
        return {
            "total_chunks": total,
            "candidates": [],
            "pair_sims": {},
            "policy_pruned": policy_pruned,
            "rerank_ms": 0.0,
            "reranker_used": False,
            "trace": {
                "bg_mu": round(bg_mu, 4),
                "bg_sigma": round(bg_sigma, 4),
                "vec_hits": 0,
                "bm25_hits": 0,
                "entity_hits": 0,
                "rrf_top12": [],
                "policy": [],
            },
        }

    # Route 1: Bi-Encoder vector Top-30 (policy-allowed & vec_sim >= min_vec_sim)
    allowed_arr = np.asarray(allowed_idx_list, dtype=np.int64)
    allowed_sims = sims[allowed_arr]
    hit_mask = allowed_sims >= float(min_vec_sim)
    hit_positions = allowed_arr[hit_mask]
    if hit_positions.size > 0:
        order = np.argsort(-sims[hit_positions])[:30]
        vec_ranked = [meta[int(hit_positions[i])]["mem_id"] for i in order.tolist()]
    else:
        vec_ranked = []

    # Route 2: Local FTS5 BM25 Top-30 (policy-allowed only)
    bm25_valid = [
        (mid, sc[0], sc[1])
        for mid, sc in bm25_scores.items()
        if mid in allowed_decisions and mid in id_to_idx and int(sc[1]) >= 1
    ]
    bm25_valid.sort(key=lambda x: (x[1], x[2]), reverse=True)
    bm25_ranked = [x[0] for x in bm25_valid[:30]]

    # Route 3: Explicit entity routing Top-30 (do not let ambient CWD hijack P=True personal queries)
    matched_ent_set = set(policy_ctx.matched_entities)
    active_topic_ents = set(policy_ctx.query_entities) | set(policy_ctx.sliding_entities)
    route3_ents = active_topic_ents if policy_ctx.has_personal_or_decision else matched_ent_set
    ent_scored: list[tuple[float, str]] = []
    if route3_ents:
        for idx_i in allowed_idx_list:
            item = meta[idx_i]
            mid = item["mem_id"]
            item_ents = item["entity_ids"]
            ent_hit = bool(item_ents and (route3_ents & set(item_ents)))
            if not ent_hit and item["memory_type"] == "legacy_untyped" and registry is not None:
                ent_hit = bool(route3_ents & set(registry.match_text(item["searchable_text"])))
            if not ent_hit:
                continue
            vsim = float(sims[idx_i])
            b_hits = int(bm25_scores.get(mid, (0.0, 0))[1])
            if vsim >= 0.36 or b_hits >= 1:
                ent_scored.append((vsim + 0.08 * min(b_hits, 4), mid))
        ent_scored.sort(key=lambda x: x[0], reverse=True)
    ent_ranked = [mid for _, mid in ent_scored[:30]]

    # Strict RRF merge over policy-allowed 3 routes -> Top-12 coarse pool
    rrf_map = _strict_rrf_ranks([vec_ranked, bm25_ranked, ent_ranked], k=rrf_k)
    coarse_ids = sorted(rrf_map.keys(), key=lambda mid: (rrf_map[mid], float(sims[id_to_idx[mid]])), reverse=True)[:12]
    survivors = [(mid, rrf_map[mid], allowed_decisions[mid]) for mid in coarse_ids]

    # Cross-project lexical collisions can also dominate the corpus median.
    # Normalize only refilled FTS hits against the policy-eligible population.
    refilled = {
        mid for mid in set(policy_ctx.refilled_ids).intersection(bm25_ranked)
        if bm25_scores[mid][0] >= 0.28 and bm25_scores[mid][1] >= 2
    }
    scoped_mu, scoped_sigma = _bayesian_bg_stats(allowed_sims) if refilled else (bg_mu, bg_sigma)

    def z_score(mid, sim):
        if mid in refilled and scoped_mu < bg_mu:
            return (sim - scoped_mu) / scoped_sigma
        return (sim - bg_mu) / bg_sigma

    policy_trace = [
        {
            "mem_id": mid,
            "memory_type": meta[id_to_idx[mid]]["memory_type"],
            "vec_sim": round(float(sims[id_to_idx[mid]]), 4),
            "z_sim": round(z_score(mid, float(sims[id_to_idx[mid]])), 3),
            "rrf": round(rrf_val, 5),
            "allowed": dec.allowed,
            "reason": dec.reason,
        }
        for mid, rrf_val, dec in survivors
    ]
    trace_summary = {
        "bg_mu": round(bg_mu, 4),
        "bg_sigma": round(bg_sigma, 4),
        "vec_hits": len(vec_ranked),
        "bm25_hits": len(bm25_ranked),
        "entity_hits": len(ent_ranked),
        "rrf_top12": [
            {"mem_id": mid, "rrf": round(rrf_map[mid], 5), "vec_sim": round(float(sims[id_to_idx[mid]]), 4)}
            for mid in coarse_ids
        ],
        "policy": policy_trace,
        "refilled_ids": sorted(refilled),
        "scoped_background": [round(scoped_mu, 4), round(scoped_sigma, 4)],
    }

    if not survivors:
        return {
            "total_chunks": total,
            "candidates": [],
            "pair_sims": {},
            "policy_pruned": policy_pruned,
            "rerank_ms": 0.0,
            "reranker_used": False,
            "trace": trace_summary,
        }

    top_pool = survivors[:max(1, int(top_rerank))] if reranker is not None else survivors
    rerank_ms, reranker_used, rr_scores = 0.0, False, None
    if reranker is not None:
        docs_for_rr = [meta[id_to_idx[mid]]["searchable_text"] for mid, _, _ in top_pool]
        t_rr = time.perf_counter()
        rr_scores = reranker.score(query, docs_for_rr)
        rerank_ms = round((time.perf_counter() - t_rr) * 1000.0, 2)
        reranker_used = True

    admitted: list[dict[str, Any]] = []
    admitted_indices: list[int] = []
    max_rrf = max((r for _, r, _ in top_pool), default=1.0) or 1.0
    query_ent_set = set(policy_ctx.query_entities)

    for idx_s, (mid, rrf_val, dec) in enumerate(top_pool):
        m_idx = id_to_idx[mid]
        item = meta[m_idx]
        vsim = float(sims[m_idx])
        z_sim = z_score(mid, vsim)
        bm25_norm, bm25_hits = bm25_scores.get(mid, (0.0, 0))
        item_ent_set = set(item["entity_ids"])
        ent_hit = bool(matched_ent_set and (item_ent_set & matched_ent_set))
        explicit_query_ent_hit = bool(item_ent_set & query_ent_set)
        topic_ent_hit = bool(item_ent_set & active_topic_ents)
        ambient_ent_hit = bool(ent_hit and not explicit_query_ent_hit)

        if rr_scores is not None:
            rr_p = float(rr_scores[idx_s])
            eff_min_rr = float(rerank_min_score)
            strong_bi_lex = z_sim >= 2.20 and vsim >= 0.54 and bm25_hits >= 2 and rr_p >= 0.12
            if explicit_query_ent_hit:
                keep = rr_p >= eff_min_rr or (rr_p >= 0.12 and z_sim >= 1.80 and bm25_hits >= 2)
            elif ambient_ent_hit and not policy_ctx.has_personal_or_decision:
                keep = z_sim >= 1.60 and (rr_p >= max(0.35, eff_min_rr) or strong_bi_lex)
            else:
                keep = (rr_p >= eff_min_rr and z_sim >= 0.90) or strong_bi_lex
            base_score = 0.68 * rr_p + 0.22 * vsim + 0.10 * bm25_norm
        else:
            rr_p = -1.0
            rrf_norm = rrf_val / max_rrf
            base_score = max(vsim, 0.72 * vsim + 0.28 * bm25_norm) + 0.08 * rrf_norm
            if explicit_query_ent_hit:
                keep = (z_sim >= 1.80 and vsim >= 0.46) or (bm25_hits >= 2 and vsim >= 0.44 and z_sim >= 1.25)
            elif policy_ctx.has_personal_or_decision and topic_ent_hit:
                keep = (z_sim >= 2.15 and vsim >= 0.48) or (z_sim >= 1.80 and vsim >= 0.45 and bm25_hits >= 1)
            elif policy_ctx.has_personal_or_decision:
                keep = (
                    (z_sim >= 2.65 and vsim >= 0.49)
                    or (z_sim >= 2.00 and vsim >= 0.46 and bm25_hits >= 2)
                    or (bm25_hits >= 3 and bm25_norm >= 0.48 and vsim >= 0.42)
                )
            elif ambient_ent_hit:
                keep = (
                    (z_sim >= 2.85 and ((vsim >= 0.58 and bm25_hits >= 1) or vsim >= 0.64))
                    or (z_sim >= 2.25 and vsim >= 0.55 and bm25_hits >= 2)
                    or (z_sim >= 1.50 and vsim >= 0.78 and bm25_hits >= 3 and bm25_norm >= 0.60)
                )
            else:
                keep = z_sim >= 2.85 and ((vsim >= 0.58 and bm25_hits >= 1) or vsim >= 0.64)

        if not keep:
            continue

        final_score = round(base_score * dec.decay_weight * dec.type_weight, 6)
        admitted_indices.append(m_idx)
        admitted.append(
            {
                "mem_id": mid,
                "chunk_id": mid,
                "doc_date": item["doc_date"],
                "section": item["section"],
                "memory_type": item["memory_type"],
                "entity_ids": list(item["entity_ids"]),
                "title": item["title"],
                "fact": item["fact"],
                "inference": item["inference"],
                "text": item["display_text"],
                "vec_sim": round(vsim, 6),
                "z_sim": round(z_sim, 4),
                "bm25_norm": round(float(bm25_norm), 6),
                "bm25_hits": int(bm25_hits),
                "rrf": round(rrf_val, 6),
                "rerank_score": round(rr_p, 6) if rr_p >= 0.0 else None,
                "policy_reason": dec.reason,
                "fused": final_score,
            }
        )

    admitted.sort(key=lambda c: c["fused"], reverse=True)

    # Pairwise cosine similarities for Layer 5 MMR
    pair_sims: dict[str, float] = {}
    if len(admitted_indices) >= 2:
        sub_mat = matrix[admitted_indices]
        p_mat = sub_mat @ sub_mat.T
        n_a = len(admitted_indices)
        for i in range(n_a):
            id_i = meta[admitted_indices[i]]["mem_id"]
            for j in range(i + 1, n_a):
                id_j = meta[admitted_indices[j]]["mem_id"]
                sim_ij = round(float(p_mat[i, j]), 4)
                pair_sims[f"{id_i}|{id_j}"] = sim_ij
                pair_sims[f"{id_j}|{id_i}"] = sim_ij

    return {
        "total_chunks": total,
        "candidates": admitted,
        "pair_sims": pair_sims,
        "policy_pruned": policy_pruned,
        "rerank_ms": rerank_ms,
        "reranker_used": reranker_used,
        "trace": trace_summary,
    }
