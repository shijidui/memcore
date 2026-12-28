"""Local FTS5 BM25 query & daemon-offline policy-filtered fallback helpers."""

from __future__ import annotations

from memcore.timeutil import now_local

import re
import sqlite3

from typing import Any

from memcore.retrieval.policy import PolicyContext, evaluate_candidate_policy, resolve_scope
from memcore.retrieval.daemon_admission import classify_explicit_candidate
from memcore.retrieval.tokenizer import select_query_tokens, tokenize_for_fts
from memcore.retrieval.visibility import batched_rows, in_scope, current_candidates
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


def scoped_bm25_query(conn, tokens, policy, registry, excluded, limit=30):
    """Scan a second page when policy may disqualify first-page hits."""
    scoped = resolve_scope(policy)
    if not scoped and (policy.retrieval_mode == "explicit" or not policy.matched_entities) and not excluded:
        return local_bm25_query(conn, tokens, limit=limit), ()
    ranked = local_bm25_query(conn, tokens, limit=2 * limit)
    if len(ranked) <= limit:
        return ranked, ()

    rows = batched_rows(conn, """SELECT mem_id, memory_type, entity_ids, doc_date, title, fact
            FROM chunks WHERE +status='active' AND mem_id IN ({marks})""", ranked)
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
            if len(results) == limit:
                break
    first_page = set(list(ranked)[:limit])
    return results, tuple(mid for mid in results if mid not in first_page)


_TOPIC_STOP_RE = re.compile(
    r"项目|相关|什么|哪个|哪些|之前|以前|我们|现在|目前|多少|怎么|如何|请问|帮我|看看|一下|的|了|呢|吗"
)
_EXPLICIT_STOP_TOKENS: frozenset[str] = frozenset({
    "the", "an", "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "have", "has", "had", "what", "why", "how", "who", "when", "where", "which", "whom",
    "whose", "my", "your", "our", "their", "his", "her", "its", "me", "you", "we", "they",
    "it", "this", "that", "these", "those", "in", "on", "at", "of", "to", "for", "with",
    "from", "by", "about", "into", "as", "or", "and", "not", "no", "can", "could", "would",
    "should", "will", "just", "please", "some", "any", "there", "here", "all",
    "如何", "怎样", "为什", "哪个", "哪些", "请问", "帮我", "一下", "可以", "是否", "有没有",
    "以前", "之前", "现在", "目前", "我们", "看看", "告诉", "知道", "多少",
})
_CJK_STOP_RUN_RE = re.compile(
    r"^(?:请问|帮我|一下|有没有|为什么|是什么|怎么样|怎么|如何|哪个|哪些|"
    r"我们|你们|他们|以前|之前|现在|目前|可以|是否|看看|告诉|知道|多少|相关|这里|那里|的|了|么|呢|吗)+$"
)
_CJK_RUN_SCAN_RE = re.compile(r"[\u4e00-\u9fff]+")
_VERSION_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])v?\d+(?:\.\d+)+(?![A-Za-z0-9_])", re.I)


def informative_query_tokens(query: str, q_tokens=None) -> set[str]:
    """Filter pure-stopword CJK runs (never splitting valid words), English stopwords, and version prefixes."""
    raw_q = query or ""
    cleaned_q = _CJK_RUN_SCAN_RE.sub(lambda m: " " if _CJK_STOP_RUN_RE.fullmatch(m.group(0)) else m.group(0), raw_q)
    raw = select_query_tokens(cleaned_q, max_tokens=32) if cleaned_q != raw_q else (
        list(q_tokens) if q_tokens is not None else select_query_tokens(cleaned_q, max_tokens=32)
    )
    drop_fragments: set[str] = set()
    for m in _VERSION_TOKEN_RE.finditer(cleaned_q):
        parts = [p.lower() for p in m.group(0).split(".") if len(p) >= 2]
        drop_fragments.update(parts)
    out: set[str] = set()
    for tok in raw:
        t = str(tok).strip().lower()
        if not t or t in _EXPLICIT_STOP_TOKENS or t in drop_fragments:
            continue
        out.add(t)
    return out


def _without_aliases(query, policy_ctx, registry):
    """Remove project aliases and stop-phrases before FTS bigramming to avoid spurious cross-word bigrams."""
    text = query
    if registry:
        for eid in policy_ctx.query_entities:
            spec = registry.get(eid)
            if spec:
                for alias in sorted(spec.aliases, key=len, reverse=True):
                    text = re.sub(re.escape(alias), " ", text, flags=re.I)
    return text


def topic_evidence(query, policy_ctx, registry):
    text = _without_aliases(query, policy_ctx, registry)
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
    *, query: str, missing_only=False, replacements=None, q_tokens=None,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    terms, overview = topic_evidence(query, policy_ctx, registry)
    inf_tokens = informative_query_tokens(query, q_tokens) if policy_ctx.retrieval_mode == "explicit" else set()
    # Keep all lexical hits independently of entity fan-out. Neither route
    # may truncate by date before the global policy and evidence scoring.
    lexical = {mid for mid, (_, ov) in bm25_scores.items() if ov >= 1}
    missing = " AND (vec IS NULL OR dim IS NULL OR length(vec) != dim*4)" if missing_only else ""
    if replacements is not None:
        cand_ids = set(replacements)
    elif policy_ctx.retrieval_mode == "explicit":
        # Without a vector, even a named entity needs at least one real FTS hit.
        cand_ids = lexical
    else:
        linked = batched_rows(conn, """
            SELECT DISTINCT c.mem_id FROM memory_links l CROSS JOIN chunks c ON c.mem_id=l.mem_id
            WHERE l.entity_id IN ({marks}) AND c.status='active'""" + missing, policy_ctx.matched_entities)
        cand_ids = lexical.union(mid for mid, in linked)
    rows = list(batched_rows(conn, """
        SELECT mem_id, doc_date, section, memory_type, entity_ids, title, fact, inference
        FROM chunks WHERE +status='active' AND mem_id IN ({marks})""" + missing,
        sorted(cand_ids - exclude_ids)))
    # Reproduce ORDER BY doc_date DESC, mem_id across batches (including ties).
    rows.sort(key=lambda row: row[0])
    rows.sort(key=lambda row: row[1], reverse=True)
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
        evidence = {}
        explicit = set(eids).intersection(policy_ctx.query_entities)
        doc_fts_toks = set(tokenize_for_fts(searchable).split())
        if policy_ctx.retrieval_mode == "explicit":
            inf_hits = len(inf_tokens & doc_fts_toks)
            tier = "replacement" if replacements is not None else classify_explicit_candidate(
                b_hits, b_norm, explicit_query_ent_hit=bool(explicit),
                informative_hits=inf_hits, informative_total=len(inf_tokens), lexical_only=True,
            )
            if tier == "none":
                continue
            evidence = dict(raw_bm25_hits=b_hits, raw_bm25_norm=b_norm, evidence_tier=tier)
            if inf_hits > 0 and b_norm < 0.01:
                b_norm = round(max(b_norm, 0.20 * inf_hits / max(len(inf_tokens), 1)), 6)
        overlap = terms.intersection(doc_fts_toks)
        if replacements is not None:
            if not set(eids).intersection(replacements[mid]):
                continue
            b_norm = 1.0
        elif explicit and overview:
            # Broad project recaps can include linked records without an attribute.
            b_norm = max(b_norm, 0.28)
        elif explicit and overlap:
            b_norm = max(b_norm, min(0.75, 0.28 + 0.47 * len(overlap) / len(terms)))
        elif not evidence and (explicit or b_hits < 2):
            continue
        if not evidence and b_norm < 0.28:
            continue
        admitted.append(
            {
                **evidence,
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
    if policy.retrieval_mode == "explicit":
        return [c for c in candidates if c.get("evidence_tier") in ("anchor", "support", "replacement")]
    if not policy.query_entities:
        return candidates
    terms, overview = topic_evidence(query, policy, registry)

    def supported(candidate):
        if candidate.get("evidence_tier") == "replacement":
            return True
        sim = candidate.get("vec_sim")
        if sim:
            return sim >= min_vec or (candidate.get("rerank_score") or 0) >= min_rr
        text = candidate["title"] + " " + candidate["fact"]
        return overview or bool(terms.intersection(tokenize_for_fts(text).split()))

    return [c for c in candidates if supported(c)]


def with_replacements(paths, conn, hits, query, policy, registry, excluded, limit):
    """Resolve an old project term to its active successor. Never render the predecessor."""
    scope = resolve_scope(policy)
    if policy.retrieval_mode == "hook" and not policy.query_entities:
        return hits
    if not scope:
        return hits
    rows = batched_rows(conn,
        """SELECT c.superseded_by, l.entity_id, c.title, c.fact
            FROM memory_links l JOIN chunks c ON c.mem_id=l.mem_id
            WHERE l.entity_id IN ({marks}) AND c.status='superseded' AND c.superseded_by<>''""",
        tuple(scope))
    history = re.search(r"弃用|淘汰|废弃|被替代|被替换", query)
    text = _without_aliases(query, policy, registry)
    stripped = re.sub(r"弃用|淘汰|废弃|被替代|被替换", " ", text)
    terms, overview = topic_evidence(stripped, policy, None)
    # Require the entire remaining question to be generic for broad history.
    broad = bool(history) and (overview or bool(re.fullmatch(
        r"(?:我们|我|之前|以前|曾经|在|和|与|里|中|哪些|什么|项目|相关|旧|历史|记录|决策|实现|方案|"
        r"过|有|是|被|了|的|请|总结|回顾|一下|[，。、？?\s])*", stripped)))
    terms -= {"我", "在", "和", "里", "中", "旧实", "旧方", "实现", "方案", "历史", "记录",
              "the", "of", "is", "was", "my", "what", "when", "how", "why"}
    if not broad and len(terms) < 2:
        return hits
    targets = {}
    for target, entity, title, fact in rows:
        if broad or len(terms.intersection(tokenize_for_fts(f"{title} {fact}").split())) >= 2:
            targets.setdefault(target, set()).add(entity)
    if not targets:
        return hits
    candidates, _, _ = fallback_bm25_policy(
        conn, {}, policy, registry, excluded, query=query, replacements=targets)
    active = in_scope(current_candidates(paths, conn, candidates), policy)
    verified = {c["mem_id"]: c for c in active}
    for c in active:
        c["evidence_tier"] = "replacement"
    if history:
        return (active + [c for c in hits if c["mem_id"] not in verified])[:limit]
    existing = {c["mem_id"] for c in hits}
    return ([verified.get(c["mem_id"], c) for c in hits]
            + [c for c in active if c["mem_id"] not in existing])[:limit]
