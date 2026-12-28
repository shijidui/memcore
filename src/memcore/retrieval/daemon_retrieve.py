"""Policy mask, three-route fusion, optional reranking and evidence classification.

Hook defaults to 30 per route and 12 coarse candidates. Explicit search scales
both depths with top_k and defers the query-wide anchor check to the client.
"""

from __future__ import annotations

from memcore.timeutil import now_local

import time
from typing import Any

import numpy as np

from memcore.retrieval.bm25_fallback import informative_query_tokens
from memcore.retrieval.daemon_admission import admit_hook_candidate, classify_explicit_candidate
from memcore.retrieval.tokenizer import tokenize_for_fts

from memcore.retrieval.policy import PolicyContext, evaluate_candidate_policy
from memcore.retrieval.daemon_index import CacheSnapshot, build_allowed_mask, entity_top_k, select_top_k_indices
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
    snapshot: CacheSnapshot | None = None,
    vec_route_k: int = 30,
    coarse_k: int = 12,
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

    # Pre-RRF 2D Policy Mask over ALL active chunks (prevents disallowed chunks stealing coarse slots!)
    today_d = now_local().date()
    if snapshot is None:
        snapshot = CacheSnapshot.build(matrix.view(), meta)
    allowed, policy_pruned = build_allowed_mask(snapshot, policy_ctx, registry, excluded)
    allowed_arr = np.flatnonzero(allowed)
    if not allowed_arr.size:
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

    # Route 1: Bi-Encoder vector top-k (policy-allowed & vec_sim >= min_vec_sim)
    indices = select_top_k_indices(sims, allowed_arr, meta, vec_route_k, float(min_vec_sim))
    vec_ranked = [meta[i]["mem_id"] for i in indices]

    # Route 2: Local FTS5 BM25 top-k (policy-allowed only)
    bm25_valid = [
        (mid, sc[0], sc[1])
        for mid, sc in bm25_scores.items()
        if mid in id_to_idx and allowed[id_to_idx[mid]] and int(sc[1]) >= 1
    ]
    bm25_valid.sort(key=lambda x: (x[1], x[2]), reverse=True)
    bm25_ranked = [x[0] for x in bm25_valid[:vec_route_k]]

    # Route 3: Explicit entity routing top-k (do not let ambient CWD hijack P=True personal queries)
    matched_ent_set = set(policy_ctx.matched_entities)
    active_topic_ents = set(policy_ctx.query_entities) | set(policy_ctx.sliding_entities)
    ent_ranked = [meta[i]["mem_id"] for i in entity_top_k(snapshot, allowed, sims, bm25_scores, policy_ctx, registry, vec_route_k)]

    # Strict RRF merge over policy-allowed 3 routes -> coarse pool
    rrf_map = _strict_rrf_ranks([vec_ranked, bm25_ranked, ent_ranked], k=rrf_k)
    coarse_ids = sorted(rrf_map.keys(), key=lambda mid: (rrf_map[mid], float(sims[id_to_idx[mid]])), reverse=True)[:coarse_k]
    survivors = []
    for mid in coarse_ids:
        item = meta[id_to_idx[mid]]
        decision = evaluate_candidate_policy(item["memory_type"], item["entity_ids"], item["doc_date"],
                                             policy_ctx, item["searchable_text"], registry, today_d)
        survivors.append((mid, rrf_map[mid], decision))

    # Cross-project lexical collisions can also dominate the corpus median.
    # Normalize only refilled FTS hits against the policy-eligible population.
    refilled = {
        mid for mid in set(policy_ctx.refilled_ids).intersection(bm25_ranked)
        if bm25_scores[mid][0] >= 0.28 and bm25_scores[mid][1] >= 2
    }
    scoped_mu, scoped_sigma = _bayesian_bg_stats(sims[allowed_arr]) if refilled else (bg_mu, bg_sigma)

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
    inf_tokens = informative_query_tokens(query) if policy_ctx.retrieval_mode == "explicit" else set()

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

        rr_p = float(rr_scores[idx_s]) if rr_scores is not None else None
        if rr_p is not None:
            base_score = 0.68 * rr_p + 0.22 * vsim + 0.10 * bm25_norm
        else:
            base_score = max(vsim, 0.72 * vsim + 0.28 * bm25_norm) + 0.08 * (rrf_val / max_rrf)
        evidence = {}
        if policy_ctx.retrieval_mode == "explicit":
            inf_hits = len(inf_tokens & set(tokenize_for_fts(item["searchable_text"]).split())) if inf_tokens else 0
            tier = classify_explicit_candidate(
                bm25_hits, bm25_norm, z_sim, vsim, explicit_query_ent_hit, rr_p, rerank_min_score,
                informative_hits=inf_hits, informative_total=len(inf_tokens), lexical_only=False,
            )
            keep = tier != "none"
            evidence = dict(evidence_tier=tier, raw_bm25_hits=bm25_hits, raw_bm25_norm=bm25_norm)
        else:
            keep = admit_hook_candidate(policy_ctx, explicit_query_ent_hit, ambient_ent_hit, topic_ent_hit,
                                        z_sim, vsim, bm25_hits, bm25_norm, rr_p, rerank_min_score)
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
                "rerank_score": round(rr_p, 6) if rr_p is not None and rr_p >= 0.0 else None,
                "policy_reason": dec.reason,
                **evidence,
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
