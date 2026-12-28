"""Hybrid BM25 + Daemon vector recall core over V4 dual databases."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local
from memcore.privacy import privacy_policy
from memcore.retrieval.visibility import safe_anchor, current_candidates, synchronized, verified_hook_hits

import array
import hashlib
import re
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, load_config
from memcore.retrieval.client import (
    dot_product,
    checked_query_vector,
    search_via_daemon,
    unpack_vec,
)
from memcore.retrieval.recall_scoring import (
    PatternCluster,
    RecallHit,
    dedup_select,
    detect_chunk_columns,
    find_pattern_clusters,
    format_recall_block,
    recency_weight,
    score_candidate,
)
from memcore.retrieval.tokenizer import (
    build_contextual_query,
    extract_clean_query,
    has_personal_signal,
    is_worker_or_subagent,
    skip_query_reason,
    tokenize_for_fts,
)
from memcore.storage.index_db import open_index_ro
from memcore.storage.obs_parser import render_chunk_display
from memcore.storage.runtime_db import RuntimeSession


def _socket_belongs_to_vault(vault_root: Path, sock_path: Path) -> bool:
    try:
        return vault_root.resolve() in sock_path.resolve().parents
    except OSError:
        return False


def _query_bm25(
    conn: sqlite3.Connection,
    fts_id_col: str,
    clean_q: str,
) -> dict[str, tuple[float, int]]:
    q_tokens = list(dict.fromkeys(tokenize_for_fts(clean_q).split()))[:24]
    bm25_scores: dict[str, tuple[float, int]] = {}
    if not q_tokens:
        return bm25_scores
    fts_expr = " OR ".join(f'"{t}"' for t in q_tokens)
    try:
        fts_rows = conn.execute(
            f"SELECT {fts_id_col}, tokens, bm25(chunks_fts) AS score FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT 36",
            (fts_expr,),
        ).fetchall()
    except sqlite3.OperationalError:
        return bm25_scores

    q_tok_set = set(q_tokens)
    for cid, doc_tokens, raw_score in fts_rows:
        doc_tok_set = set((doc_tokens or "").split())
        overlap = len(q_tok_set & doc_tok_set)
        coverage = overlap / max(len(q_tok_set), 1)
        abs_s = abs(float(raw_score))
        norm = abs_s / (abs_s + 8.0) if abs_s > 0.0 else 0.0
        if overlap >= 3 and coverage >= 0.30:
            norm = max(norm, min(0.85, 0.25 + 0.60 * coverage))
        bm25_scores[str(cid)] = (norm, overlap)
    return bm25_scores


@vault_clock
def recall_detailed(
    query: str,
    top_k: int = 3,
    timeout: float = 0.25,
    use_daemon: bool = True,
    profile_dir: Path | str | None = None,
    sock_path: Path | None = None,
    busy_ms: int = 120,
    exclude_ids: set[str] | None = None,
    use_daemon_search: bool | None = None,
    *, for_hook: bool = False,
) -> tuple[list[RecallHit], str]:
    clean_q = extract_clean_query(query)
    if skip_query_reason(clean_q):
        return [], "skipped"

    paths = VaultPaths.from_dir(profile_dir)
    db_path = paths.index_db if paths.index_db.is_file() else paths.legacy_db
    if not db_path.is_file():
        return [], "no_db"

    effective_sock = sock_path or paths.sock_path
    excluded = exclude_ids or set()
    conn = open_index_ro(db_path, timeout=max(0.2, timeout), busy_ms=busy_ms)
    try:
        id_col, text_col, has_status = detect_chunk_columns(conn)
        if for_hook and not (has_status and id_col == "mem_id"):
            return [], "empty"  # Unmigrated cache cannot certify visibility.

        def finish(scored, mode, pairs=None):
            scored.sort(key=lambda item: item[0].fused, reverse=True)
            hits = dedup_select(scored, top_k=top_k, daemon_dup_pairs=pairs)
            if for_hook:
                hits = verified_hook_hits(paths, conn, hits, legacy=True)
            return hits, mode

        fts_id_col = "mem_id" if id_col == "mem_id" else "chunk_id"
        bm25_scores = _query_bm25(conn, fts_id_col, clean_q)

        today_d = now_local().date()
        has_personal = has_personal_signal(clean_q)
        allow_matrix = (
            use_daemon_search
            if use_daemon_search is not None
            else _socket_belongs_to_vault(paths.root, effective_sock)
        )

        if use_daemon and allow_matrix:
            d_res = search_via_daemon(
                clean_q,
                sock_path=effective_sock,
                min_sim=0.46,
                include_ids=list(bm25_scores.keys()),
                dedup_thresh=0.85,
                timeout=timeout, index_conn=conn,
            )
            if d_res is not None:
                if int(d_res.get("total_chunks", 0)) == 0:
                    return [], "empty"
                dup_set: set[tuple[str, str]] = {
                    (str(p[0]), str(p[1]))
                    for p in (d_res.get("dup_pairs") or [])
                    if isinstance(p, list) and len(p) == 2
                }
                scored_fast: list[tuple[RecallHit, array.array[float] | None, set[str]]] = []
                candidates = d_res.get("candidates") or []
                if has_status and id_col == "mem_id":
                    candidates = current_candidates(paths, conn, candidates, legacy=True)
                for cand in candidates:
                    cid = str(cand.get("chunk_id") or cand.get("mem_id") or "")
                    if not cid or cid in excluded:
                        continue
                    bm25_norm, bm25_hits = bm25_scores.get(cid, (0.0, 0))
                    hit = score_candidate(
                        cid=cid,
                        doc_date=str(cand["doc_date"]),
                        section=str(cand["section"]),
                        raw_text=str(cand["text"]),
                        vec_sim=float(cand["vec_sim"]),
                        bm25_norm=bm25_norm,
                        bm25_hits=bm25_hits,
                        mode="hybrid",
                        today_d=today_d,
                        has_personal=has_personal,
                    )
                    if hit is not None:
                        scored_fast.append((hit, None, set(tokenize_for_fts(hit.text).split())))
                return finish(scored_fast, "hybrid", dup_set)

        # A rejected matrix search must never be retried against unchecked vectors.
        q_vec = None
        if use_daemon and not allow_matrix:
            q_vec = checked_query_vector(conn, clean_q, effective_sock, timeout)

        active_where = "status = 'active'" if has_status else "1 = 1"
        has_structured = id_col == "mem_id"
        if has_structured and has_status and not synchronized(paths, conn):
            return [], "empty"
        if q_vec is None:
            if not conn.execute(f"SELECT 1 FROM chunks WHERE {active_where} LIMIT 1").fetchone():
                return [], "empty"
            cand_ids = [cid for cid in bm25_scores if cid not in excluded]
            if not cand_ids:
                return [], "bm25_fallback"
            placeholders = ",".join("?" for _ in cand_ids)
            if has_structured:
                raw_rows = conn.execute(
                    f"SELECT {id_col}, doc_date, section, title, fact, inference FROM chunks WHERE {active_where} AND {id_col} IN ({placeholders})",
                    cand_ids,
                ).fetchall()
                rows = [
                    (cid, dd, sec, render_chunk_display(str(t or ""), str(f or ""), str(inf or "")))
                    for cid, dd, sec, t, f, inf in raw_rows
                ]
            else:
                rows = conn.execute(
                    f"SELECT {id_col}, doc_date, section, {text_col} FROM chunks WHERE {active_where} AND {id_col} IN ({placeholders})",
                    cand_ids,
                ).fetchall()
            scored_bm25: list[tuple[RecallHit, array.array[float] | None, set[str]]] = []
            for cid, doc_date, section, text in rows:
                bm25_norm, bm25_hits = bm25_scores.get(str(cid), (0.0, 0))
                hit = score_candidate(
                    cid=str(cid), doc_date=str(doc_date), section=str(section), raw_text=str(text),
                    vec_sim=0.0, bm25_norm=bm25_norm, bm25_hits=bm25_hits,
                    mode="bm25_fallback", today_d=today_d, has_personal=has_personal,
                )
                if hit is not None:
                    scored_bm25.append((hit, None, set(tokenize_for_fts(hit.text).split())))
            return finish(scored_bm25, "bm25_fallback")

        if has_structured:
            raw_rows2 = conn.execute(
                f"SELECT {id_col}, doc_date, section, title, fact, inference, vec FROM chunks WHERE {active_where}"
            ).fetchall()
            rows2 = [
                (cid, dd, sec, render_chunk_display(str(t or ""), str(f or ""), str(inf or "")), vb)
                for cid, dd, sec, t, f, inf, vb in raw_rows2
            ]
        else:
            rows2 = conn.execute(
                f"SELECT {id_col}, doc_date, section, {text_col}, vec FROM chunks WHERE {active_where}"
            ).fetchall()
        if not rows2:
            return [], "empty"

        scored_items: list[tuple[RecallHit, array.array[float] | None, set[str]]] = []
        for cid, doc_date, section, text, vec_blob in rows2:
            if str(cid) in excluded:
                continue
            vec_arr = unpack_vec(vec_blob) if vec_blob is not None else None
            vec_sim = dot_product(q_vec, vec_arr) if vec_arr is not None else 0.0
            bm25_norm, bm25_hits = bm25_scores.get(str(cid), (0.0, 0))
            hit = score_candidate(
                cid=str(cid), doc_date=str(doc_date), section=str(section), raw_text=str(text),
                vec_sim=vec_sim, bm25_norm=bm25_norm, bm25_hits=bm25_hits,
                mode="hybrid", today_d=today_d, has_personal=has_personal,
            )
            if hit is not None:
                scored_items.append((hit, vec_arr, set(tokenize_for_fts(hit.text).split())))
        return finish(scored_items, "hybrid")
    finally:
        conn.close()


@vault_clock
def run_session_hook_recall(
    conversation_id: str,
    raw_user_input: str,
    top_k: int = 3,
    timeout: float = 0.25,
    use_daemon: bool = True,
    profile_dir: Path | str | None = None,
    sock_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
    client: str = "",
    cwd_matched: bool = False,
) -> str:
    """Session-aware recall entrypoint using at most 2 SQLite connections per turn."""
    t0 = time.perf_counter()
    if not raw_user_input or not raw_user_input.strip() or not privacy_policy(raw_user_input).retrieve:
        return ""

    paths = VaultPaths.from_dir(profile_dir)
    has_index_db = paths.index_db.is_file()
    has_legacy_db = paths.legacy_db.is_file()
    if not has_index_db and not has_legacy_db:
        return ""

    conv_id = (conversation_id or "").strip()
    eff_client = client or (conv_id.split(":", 1)[0].strip().lower() if ":" in conv_id else "")
    rt_db = paths.runtime_db if (has_index_db or paths.runtime_db.is_file()) else paths.legacy_db

    with RuntimeSession(rt_db, timeout=0.25, busy_ms=120) as rt:
        if is_worker_or_subagent(raw_user_input, env=env, hook_payload=hook_payload):
            rt.insert_recall_log(
                mode="skipped", skip_reason="worker", elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                hit_count=0, hit_ids="", top_fused=0.0, client=eff_client, cwd_matched=cwd_matched,
            )
            rt.commit()
            return ""

        clean_q = extract_clean_query(raw_user_input)
        reason = skip_query_reason(clean_q, env=env, hook_payload=hook_payload)
        if reason:
            rt.insert_recall_log(
                mode="skipped", skip_reason=reason, elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                hit_count=0, hit_ids="", top_fused=0.0, client=eff_client, cwd_matched=cwd_matched,
            )
            rt.commit()
            return ""

        input_hash = hashlib.sha256(clean_q.encode("utf-8")).hexdigest()
        topic_anchor = ""
        injected_set: set[str] = set()
        turn_seq = 1
        if conv_id:
            prev = rt.get_dedup(conv_id)
            ttl = load_config(paths)["retrieval"]["dedup_window_minutes"] * 60
            if prev and 0 <= time.time() - prev["updated_at"] < ttl:
                if prev["last_input_hash"] == input_hash:
                    return ""
                turn_seq = prev["turn_seq"] + 1
                topic_anchor = safe_anchor(prev["topic_anchor"])
                injected_set = {x for x in prev["injected_ids"].split(",") if x}
            if not topic_anchor:
                topic_anchor = safe_anchor(clean_q)

        effective_q = build_contextual_query(clean_q, topic_anchor)
        hits, mode = recall_detailed(
            effective_q, top_k=top_k, timeout=timeout, use_daemon=use_daemon,
            profile_dir=paths.root, sock_path=sock_path, busy_ms=120, exclude_ids=injected_set, for_hook=True,
        )
        block = format_recall_block(hits)
        if conv_id:
            new_injected = list(dict.fromkeys([*sorted(injected_set), *(h.chunk_id for h in hits)]))[-60:]
            rt.upsert_dedup(
                conversation_id=conv_id, turn_seq=turn_seq, last_input_hash=input_hash,
                topic_anchor=topic_anchor, injected_ids=",".join(new_injected),
            )

        rt.insert_recall_log(
            mode=mode, skip_reason="", elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            hit_count=len(hits), hit_ids=",".join(h.chunk_id for h in hits),
            top_fused=max((h.fused for h in hits), default=0.0),
            client=eff_client, cwd_matched=cwd_matched,
        )
        rt.commit()
        return block


__all__ = [
    "PatternCluster",
    "RecallHit",
    "dedup_select",
    "find_pattern_clusters",
    "format_recall_block",
    "recall_detailed",
    "recency_weight",
    "run_session_hook_recall",
]
