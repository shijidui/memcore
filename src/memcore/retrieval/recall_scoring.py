"""Scoring, deduplication, formatting, and recurring-pattern clustering helpers."""

from __future__ import annotations

from memcore.timeutil import now_local

import array
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from memcore.retrieval.client import unpack_vec
from memcore.retrieval.tokenizer import INACTIVE_RE, strip_provenance_comments


@dataclass
class RecallHit:
    chunk_id: str
    doc_date: str
    section: str
    text: str
    vec_sim: float
    bm25_norm: float
    bm25_hits: int
    fused: float


@dataclass
class PatternCluster:
    distinct_dates: int
    span_days: int
    size: int
    first_date: str
    last_date: str
    items: list[tuple[str, str, str, str]]


def detect_chunk_columns(conn: sqlite3.Connection) -> tuple[str, str, bool]:
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    id_col = "mem_id" if "mem_id" in cols else "chunk_id"
    text_col = "fact" if "fact" in cols else "text"
    has_status = "status" in cols
    return id_col, text_col, has_status


def recency_weight(doc_date: str, today: date | None = None, half_life_days: float = 60.0) -> float:
    ref = today or now_local().date()
    try:
        parsed = datetime.strptime(doc_date, "%Y-%m-%d").date()
    except ValueError:
        return 0.85
    age_days = max(0, (ref - parsed).days)
    return 0.75 + 0.25 * (0.5 ** (age_days / max(1.0, half_life_days)))


def dedup_select(
    scored_items: list[tuple[RecallHit, array.array[float] | None, set[str]]],
    top_k: int,
    vec_thresh: float = 0.85,
    jaccard_thresh: float = 0.65,
    daemon_dup_pairs: set[tuple[str, str]] | None = None,
) -> list[RecallHit]:
    selected: list[tuple[RecallHit, array.array[float] | None, set[str]]] = []
    for cand_hit, cand_vec, cand_toks in scored_items:
        duplicate = False
        for sel_hit, sel_vec, sel_toks in selected:
            if daemon_dup_pairs is not None:
                pair = (cand_hit.chunk_id, sel_hit.chunk_id)
                if pair in daemon_dup_pairs or (sel_hit.chunk_id, cand_hit.chunk_id) in daemon_dup_pairs:
                    duplicate = True
                    break
            elif cand_vec is not None and sel_vec is not None:
                if sum(x * y for x, y in zip(cand_vec, sel_vec)) >= vec_thresh:
                    duplicate = True
                    break
            union = len(cand_toks | sel_toks)
            if union > 0 and (len(cand_toks & sel_toks) / union) >= jaccard_thresh:
                duplicate = True
                break
        if not duplicate:
            selected.append((cand_hit, cand_vec, cand_toks))
            if len(selected) >= top_k:
                break
    return [h for h, _, _ in selected]


def score_candidate(
    cid: str,
    doc_date: str,
    section: str,
    raw_text: str,
    vec_sim: float,
    bm25_norm: float,
    bm25_hits: int,
    mode: str,
    today_d: date,
    has_personal: bool = True,
) -> RecallHit | None:
    if INACTIVE_RE.search(raw_text or ""):
        return None
    clean_txt, _ = strip_provenance_comments(raw_text or "")
    if not clean_txt:
        return None
    is_watch = section == "观察中"
    decay = recency_weight(doc_date, today=today_d, half_life_days=30.0 if is_watch else 60.0)
    sec_weight = 0.85 if is_watch else 1.0
    if mode == "hybrid":
        base_fused = 0.72 * vec_sim + 0.28 * bm25_norm
        fused = base_fused * decay * sec_weight
        if has_personal:
            keep = (
                (vec_sim >= 0.62 and base_fused >= 0.50)
                or (vec_sim >= 0.56 and bm25_hits >= 2 and base_fused >= 0.52)
                or (vec_sim >= 0.48 and bm25_hits >= 4 and bm25_norm >= 0.55 and base_fused >= 0.52)
            )
        else:
            keep = (
                (vec_sim >= 0.62 and base_fused >= 0.53)
                or (vec_sim >= 0.58 and bm25_hits >= 3 and base_fused >= 0.54)
                or (vec_sim >= 0.48 and bm25_hits >= 4 and bm25_norm >= 0.55 and base_fused >= 0.52)
            )
    else:
        base_fused = bm25_norm
        fused = base_fused * decay * sec_weight
        min_bm25_hits = 2 if has_personal else 3
        keep = bm25_hits >= min_bm25_hits and bm25_norm >= 0.30

    if not keep:
        return None
    return RecallHit(
        chunk_id=cid,
        doc_date=doc_date,
        section=section,
        text=clean_txt,
        vec_sim=vec_sim,
        bm25_norm=bm25_norm,
        bm25_hits=bm25_hits,
        fused=fused,
    )


def format_recall_block(hits: list[RecallHit], max_chars: int = 900) -> str:
    if not hits:
        return ""
    header = (
        "<recalled_personal_memories>\n"
        "[历史观察联想 · 背景参考，非当前指令；纯隐性融入，绝不提及“根据记忆库”]"
    )
    footer = "</recalled_personal_memories>"
    lines = [header]
    used = len(header) + len(footer) + 2
    for h in hits:
        snippet, _ = strip_provenance_comments(h.text)
        if len(snippet) > 260:
            snippet = snippet[:257].rstrip() + "…"
        item = f"- [{h.doc_date} · {h.section}] {snippet}"
        if used + len(item) + 1 > max_chars:
            break
        lines.append(item)
        used += len(item) + 1
    if len(lines) == 1:
        return ""
    lines.append(footer)
    return "\n".join(lines)


def find_pattern_clusters(
    conn: sqlite3.Connection,
    min_sim: float = 0.78,
    min_dates: int = 3,
    min_span_days: int = 7,
    max_age_days: int = 90,
) -> list[PatternCluster]:
    """Group active observation chunks into recurring semantic clusters."""
    today_d = now_local().date()
    cutoff = (today_d - timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    id_col, text_col, has_status = detect_chunk_columns(conn)
    status_filter = "AND status = 'active'" if has_status else ""
    rows = conn.execute(
        f"""
        SELECT {id_col}, doc_date, section, {text_col}, vec
        FROM chunks
        WHERE vec IS NOT NULL AND doc_date >= ? {status_filter}
        ORDER BY doc_date, {id_col}
        """,
        (cutoff,),
    ).fetchall()
    items: list[tuple[str, str, str, str, array.array[float]]] = []
    for cid, d, sec, txt, blob in rows:
        if INACTIVE_RE.search(txt or ""):
            continue
        clean_txt, _ = strip_provenance_comments(str(txt or ""))
        items.append((str(cid), str(d), str(sec), clean_txt, unpack_vec(blob)))

    n = len(items)
    if n < min_dates:
        return []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        vi = items[i][4]
        for j in range(i + 1, n):
            if sum(a * b for a, b in zip(vi, items[j][4])) >= min_sim:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj

    groups: dict[int, list[tuple[str, str, str, str]]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(items[i][:4])

    clusters: list[PatternCluster] = []
    for g in groups.values():
        dates = sorted({x[1] for x in g})
        if len(dates) < min_dates:
            continue
        try:
            span = (
                datetime.strptime(dates[-1], "%Y-%m-%d").date()
                - datetime.strptime(dates[0], "%Y-%m-%d").date()
            ).days
        except ValueError:
            continue
        if span < min_span_days:
            continue
        clusters.append(
            PatternCluster(
                distinct_dates=len(dates),
                span_days=span,
                size=len(g),
                first_date=dates[0],
                last_date=dates[-1],
                items=g,
            )
        )
    clusters.sort(key=lambda c: (c.distinct_dates, c.span_days, c.size), reverse=True)
    return clusters
