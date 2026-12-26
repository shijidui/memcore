"""Local FTS5 BM25 query & daemon-offline policy-filtered fallback helpers."""

from __future__ import annotations

from memcore.timeutil import now_local

import re
import sqlite3

from typing import Any

from memcore.retrieval.policy import PolicyContext, evaluate_candidate_policy
from memcore.retrieval.tokenizer import tokenize_for_fts
from memcore.retrieval.visibility import in_scope, current_candidates
from memcore.state.entities import EntityRegistry
from memcore.storage.chunk_text import compose_searchable_text, render_chunk_display


def local_bm25_query(
    conn: sqlite3.Connection,
    q_tokens: list[str],
    limit: int = 30,
) -> dict[str, tuple[float, int]]:
    if not q_tokens:
        return {}
    fts_expr = " OR ".join(f'"{t}"' for t in q_tokens)
    try:
        rows = conn.execute(
            "SELECT mem_id, tokens, bm25(chunks_fts) AS score FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?",
            (fts_expr, int(limit)),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    q_set = set(q_tokens)
    scores: dict[str, tuple[float, int]] = {}
    for mid, doc_toks, raw_score in rows:
        overlap = len(q_set & set((doc_toks or "").split()))
        if overlap < 1:
            continue
        cov = overlap / max(len(q_set), 1)
        abs_s = abs(float(raw_score))
        norm = abs_s / (abs_s + 8.0) if abs_s > 0.0 else 0.0
        if overlap >= 3 and cov >= 0.25:
            norm = max(norm, min(0.85, 0.25 + 0.60 * cov))
        scores[str(mid)] = (round(norm, 6), overlap)
    return scores


def scoped_bm25_query(conn, tokens, policy, registry, excluded):
    """Read at most two pages in one FTS ranking. Keep the daemon contract at 30."""
    if not policy.matched_entities:
        return local_bm25_query(conn, tokens, limit=30), ()
    ranked = local_bm25_query(conn, tokens, limit=60)
    if len(ranked) <= 30:
        return ranked, ()

    marks = ",".join("?" for _ in ranked)
    rows = conn.execute(
        f"""SELECT mem_id, memory_type, entity_ids, doc_date, title, fact
            FROM chunks WHERE status='active' AND mem_id IN ({marks})""", tuple(ranked)
    )
    candidates = [
        dict(mem_id=mid, memory_type=kind, entity_ids=[e.strip() for e in ids.split(",") if e.strip()],
             doc_date=day, title=title, fact=fact)
        for mid, kind, ids, day, title, fact in rows if mid not in excluded
    ]
    allowed = {c["mem_id"]: c for c in in_scope(candidates, policy)}
    results = {}
    today = now_local().date()
    for mid, score in ranked.items():
        candidate = allowed.get(mid)
        if not candidate:
            continue
        decision = evaluate_candidate_policy(
            candidate["memory_type"], candidate["entity_ids"], candidate["doc_date"], policy,
            compose_searchable_text(candidate["title"], candidate["fact"]), registry, today,
        )
        if decision.allowed:
            results[mid] = score
            if len(results) == 30:
                break
    first_page = set(list(ranked)[:30])
    return results, tuple(mid for mid in results if mid not in first_page)


_TOPIC_STOP_RE = re.compile(
    r"项目|相关|什么|哪个|哪些|之前|以前|我们|现在|目前|多少|怎么|如何|请问|帮我|看看|一下|的|了|呢|吗"
)


def topic_evidence(query, policy_ctx, registry):
    """Remove project aliases and stop-phrases before FTS bigramming to avoid spurious cross-word bigrams."""
    text = query
    if registry:
        for eid in policy_ctx.query_entities:
            spec = registry.get(eid)
            if spec:
                for alias in sorted(spec.aliases, key=len, reverse=True):
                    text = re.sub(re.escape(alias), " ", text, flags=re.I)
    overview = bool(re.fullmatch(
        r"(?:请|帮我|看看|总结|回顾|介绍|一下|最近|当前|目前|之前|以前|整体|总体|的|项目|相关|\s)*"
        r"(?:进展|进度|概况|概览|现状|回顾|总结|情况|怎么样|定了什么|说过什么|有哪些决策|决策|约定|规则)"
        r"(?:如何|怎样|怎么样|了|呢|吗|[？?\s])*", text
    ))
    cleaned = _TOPIC_STOP_RE.sub(" ", text)
    terms = set(tokenize_for_fts(cleaned).split())
    return terms, overview


def fallback_bm25_policy(
    conn: sqlite3.Connection,
    bm25_scores: dict[str, tuple[float, int]],
    policy_ctx: PolicyContext,
    registry: EntityRegistry | None,
    exclude_ids: set[str],
    *, query: str, missing_only=False, replacements=None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    terms, overview = topic_evidence(query, policy_ctx, registry)
    cand_ids = {mid for mid, (_, ov) in bm25_scores.items() if ov >= 1}
    entities = policy_ctx.matched_entities
    if entities and replacements is None:
        marks = ",".join("?" for _ in entities)
        cand_ids.update(row[0] for row in conn.execute(
            f"SELECT mem_id FROM memory_links WHERE entity_id IN ({marks})", entities
        ))
    cand_ids = sorted((cand_ids if replacements is None else set(replacements)) - exclude_ids)
    if not cand_ids:
        return [], 0, []
    placeholders = ",".join("?" for _ in cand_ids)
    rows = conn.execute(
        f"""
        SELECT mem_id, doc_date, section, memory_type, entity_ids, title, fact, inference
        FROM chunks WHERE status = 'active' AND mem_id IN ({placeholders})
        {"AND (vec IS NULL OR dim IS NULL OR length(vec) != dim*4)" if missing_only else ""}
        ORDER BY doc_date DESC, mem_id
        """,
        cand_ids,
    ).fetchall()
    today_d = now_local().date()
    admitted: list[dict[str, Any]] = []
    pruned = 0
    policy_trace: list[dict[str, Any]] = []

    for mid, dd, sec, mtype, ent_s, title, fact, inf in rows:
        eids = [e.strip() for e in str(ent_s or "").split(",") if e.strip()]
        searchable = compose_searchable_text(str(title or ""), str(fact or ""))
        dec = evaluate_candidate_policy(str(mtype or "legacy_untyped"), eids, str(dd), policy_ctx, searchable, registry, today_d)
        policy_trace.append({"mem_id": str(mid), "memory_type": str(mtype), "allowed": dec.allowed, "reason": dec.reason})
        if not dec.allowed:
            pruned += 1
            continue
        b_norm, b_hits = bm25_scores.get(str(mid), (0.0, 0))
        explicit = set(eids).intersection(policy_ctx.query_entities)
        overlap = terms.intersection(tokenize_for_fts(searchable).split())
        if replacements is not None:
            if not explicit.intersection(replacements[mid]):
                continue
            b_norm = 1.0
        elif explicit and overview:
            # Broad project recaps can include linked records without an attribute.
            b_norm = max(b_norm, 0.28)
        elif explicit and overlap:
            b_norm = max(b_norm, min(0.75, 0.28 + 0.47 * len(overlap) / len(terms)))
        elif explicit or b_hits < 2:
            continue
        if b_norm < 0.28:
            continue
        admitted.append(
            {
                "mem_id": str(mid), "chunk_id": str(mid), "doc_date": str(dd), "section": str(sec),
                "memory_type": str(mtype), "entity_ids": eids, "title": str(title or ""),
                "fact": str(fact or ""), "inference": str(inf or ""),
                "text": render_chunk_display(str(title or ""), str(fact or ""), str(inf or "")),
                "vec_sim": 0.0, "bm25_norm": b_norm, "bm25_hits": b_hits, "rrf": 0.0,
                "rerank_score": None, "policy_reason": dec.reason,
                "fused": round(b_norm * dec.decay_weight * dec.type_weight, 6),
            }
        )
    admitted.sort(key=lambda c: c["fused"], reverse=True)
    return admitted, pruned, policy_trace


def supported_candidates(candidates, query, policy, registry, min_vec, min_rr):
    """Unscored daemon rows need lexical evidence in a named project."""
    if not policy.query_entities:
        return candidates
    terms, overview = topic_evidence(query, policy, registry)

    def supported(candidate):
        sim = candidate.get("vec_sim")
        if sim:
            return sim >= min_vec or (candidate.get("rerank_score") or 0) >= min_rr
        text = candidate["title"] + " " + candidate["fact"]
        return overview or bool(terms.intersection(tokenize_for_fts(text).split()))

    return [c for c in candidates if supported(c)]


def with_replacements(paths, conn, hits, query, policy, registry, excluded, limit):
    """Resolve an old project term to its active successor. Never render the predecessor."""
    scope = policy.query_entities
    if not scope:
        return hits
    marks = ",".join("?" for _ in scope)
    rows = conn.execute(
        f"""SELECT c.superseded_by, l.entity_id, c.title, c.fact
            FROM memory_links l JOIN chunks c ON c.mem_id=l.mem_id
            WHERE l.entity_id IN ({marks}) AND c.status='superseded' AND c.superseded_by<>''""",
        tuple(scope))
    terms, _ = topic_evidence(query, policy, registry)
    history = re.search(r"弃用|淘汰|废弃|被替代|被替换", query)
    targets = {}
    for target, entity, title, fact in rows:
        if history or len(terms.intersection(tokenize_for_fts(f"{title} {fact}").split())) >= 2:
            targets.setdefault(target, set()).add(entity)
    if not targets:
        return hits
    candidates, _, _ = fallback_bm25_policy(
        conn, {}, policy, registry, excluded, query=query, replacements=targets)
    active = in_scope(current_candidates(paths, conn, candidates), policy)
    existing = {c["mem_id"] for c in hits}
    if history:
        return (active + [c for c in hits if c["mem_id"] not in targets])[:limit]
    return (hits + [c for c in active if c["mem_id"] not in existing])[:limit]
