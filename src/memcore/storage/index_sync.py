"""Incremental bi-temporal Markdown -> `index.sqlite` synchronization & checkpointing."""

from __future__ import annotations

from memcore.timeutil import vault_clock

import sqlite3
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, now_shanghai_str
from memcore.model_identity import index_identity, require_match, resolve_identity, ModelMismatch
from memcore.retrieval.client import embed_via_daemon_checked, pack_vec
from memcore.retrieval.tokenizer import tokenize_for_fts
from memcore.storage.index_db import (
    checkpoint_truncate,
    ensure_index_schema,
    get_index_meta,
    read_index_rev,
    set_index_meta,
    write_index_rev,
)
from memcore.storage.obs_parser import ObservationChunk, unique_observations


def _entity_list(entity_ids: str) -> list[str]:
    return [e.strip() for e in str(entity_ids or "").split(",") if e.strip()]


def _missing_count(conn):
    return str(conn.execute(
        "SELECT count(*) FROM chunks WHERE status='active' AND "
        "(vec IS NULL OR dim IS NULL OR length(vec) != dim * 4)"
    ).fetchone()[0])


def _sync_fts(conn, active, active_ids, rowids, duplicates, stale, updates):
    def insert(rows):
        conn.executemany("INSERT INTO chunks_fts(mem_id, doc_date, tokens) VALUES (?, ?, ?)",
                         ((c.mem_id, c.doc_date, tokenize_for_fts(c.searchable_text)) for c in rows))

    def valid():
        total, distinct = conn.execute("SELECT count(*), count(DISTINCT mem_id) FROM chunks_fts").fetchone()
        return total == distinct == len(active_ids) and all(
            mid in active_ids for mid, in conn.execute("SELECT mem_id FROM chunks_fts"))

    if not rowids or duplicates or len(stale) + len(updates) > max(512, len(active) // 2):
        if rowids:
            conn.execute("DELETE FROM chunks_fts")
        insert(active)
    else:
        changed = stale + [c.mem_id for c in updates]
        conn.executemany("DELETE FROM chunks_fts WHERE rowid = ?",
                         ((rid,) for mid in changed for rid in rowids.get(mid, ())))
        insert(updates)
    if not valid():
        conn.execute("DELETE FROM chunks_fts")
        insert(active)
        if not valid():
            raise RuntimeError("FTS active ID invariant failed")


@vault_clock
def sync_index_db(
    paths: VaultPaths,
    use_daemon: bool = True,
    sock_path: Path | None = None,
    ssot_rev: int | None = None,
    embed_model_tag: str | None = None,
    force_rev_bump: bool = False,
    expected_identity=None,
) -> dict[str, Any]:
    """Incrementally sync `observations/*.md` into `index.sqlite`, checkpoint TRUNCATE, and bump `index.rev`."""
    paths.index_dir.mkdir(parents=True, exist_ok=True)
    effective_sock = sock_path or paths.sock_path

    tag_override = embed_model_tag
    identity = resolve_identity(paths, use_daemon, effective_sock, tag_override, expected_identity)
    embed_model_tag, fp = identity
    all_chunks = list(unique_observations(paths))
    active_chunks = [c for c in all_chunks if c.status == "active"]
    inactive_chunks = [c for c in all_chunks if c.status != "active"]

    conn = sqlite3.connect(str(paths.index_db), timeout=5.0)
    try:
        ensure_index_schema(conn, busy_ms=1500, embed_model_tag=embed_model_tag)
        conn.execute("BEGIN IMMEDIATE")
        previous = index_identity(conn)
        if expected_identity:
            require_match(previous, identity)
        model_changed = previous.tag != embed_model_tag or bool(
            previous.fingerprint and fp and previous.fingerprint != fp)
        # Offline reuse must never erase a known fingerprint.
        fp = fp or ("" if model_changed else previous.fingerprint)

        existing_by_id: dict[str, tuple[tuple[str, ...], int | None, bytes | None]] = {}
        existing_by_hash: dict[str, tuple[int, bytes]] = {}
        for row in conn.execute(
            """
            SELECT mem_id, doc_path, doc_date, section, memory_type, status,
                   title, fact, inference, content_hash, source_span, entity_ids,
                   superseded_by, valid_from, valid_until, retracted_at, dim, vec
            FROM chunks
            """
        ):
            mid = str(row[0])
            meta_tuple = tuple(str(x or "") for x in row[1:16])
            dim, vec = row[16], row[17]
            chash = meta_tuple[8]
            existing_by_id[mid] = (meta_tuple, dim, None if model_changed else vec)
            if not model_changed and vec is not None and dim is not None and chash not in existing_by_hash:
                existing_by_hash[chash] = (int(dim), vec)

        existing_fts_rowids: dict[str, list[int]] = {}
        for rid, mid in conn.execute("SELECT rowid, mem_id FROM chunks_fts"):
            existing_fts_rowids.setdefault(mid, []).append(rid)
        has_dup_fts = any(len(rids) > 1 for rids in existing_fts_rowids.values())

        current_ids = {c.mem_id for c in all_chunks}
        active_ids = {c.mem_id for c in active_chunks}
        stale_ids = [mid for mid in existing_by_id if mid not in current_ids]
        stale_fts_ids = [mid for mid in existing_fts_rowids if mid not in active_ids]

        to_embed: list[ObservationChunk] = []
        resolved: dict[str, tuple[int | None, bytes | None]] = {}
        for c in all_chunks:
            if c.status != "active":
                resolved[c.mem_id] = (None, None)
                continue
            prev = existing_by_id.get(c.mem_id)
            if prev and prev[0][8] == c.content_hash and prev[2] is not None:
                resolved[c.mem_id] = (prev[1], prev[2])
            elif c.content_hash in existing_by_hash:
                resolved[c.mem_id] = existing_by_hash[c.content_hash]
            else:
                to_embed.append(c)

        dimensions = {dim for dim, vec in resolved.values() if vec is not None}
        newly_embedded = 0
        if to_embed and use_daemon and identity.fingerprint:
            for i in range(0, len(to_embed), 16):
                batch = to_embed[i : i + 16]
                vecs, actual = embed_via_daemon_checked(
                    [c.searchable_text for c in batch], effective_sock, timeout=5.0, expected=identity)
                require_match(identity, actual)
                if not vecs and expected_identity:
                    raise ModelMismatch("Incomplete embedding batch")
                if isinstance(vecs, list) and len(vecs) == len(batch):
                    for c, vec in zip(batch, vecs):
                        dimensions.add(len(vec))
                        if len(dimensions) != 1:
                            raise ModelMismatch("Inconsistent embedding dimensions")
                        packed = pack_vec(vec)
                        resolved[c.mem_id] = (len(vec), packed)
                        existing_by_hash[c.content_hash] = (len(vec), packed)
                        newly_embedded += 1
                else:
                    for c in batch:
                        resolved[c.mem_id] = (None, None)
        else:
            for c in to_embed:
                resolved[c.mem_id] = (None, None)

        if use_daemon and identity.fingerprint:
            resolve_identity(paths, True, effective_sock, tag_override, identity)
        ts = now_shanghai_str()
        chunks_to_upsert: list[ObservationChunk] = []
        fts_to_upsert: list[ObservationChunk] = []
        for c in all_chunks:
            _, vec_val = resolved[c.mem_id]
            prev = existing_by_id.get(c.mem_id)
            cur_meta = (
                c.doc_path, c.doc_date, c.section, c.memory_type, c.status,
                c.title, c.fact, c.inference, c.content_hash, c.source_span,
                c.entity_ids, c.superseded_by, c.valid_from, c.valid_until, c.retracted_at,
            )
            needs_write = (
                prev is None
                or model_changed
                or prev[0] != cur_meta
                or (c.status == "active" and prev[2] is None and vec_val is not None)
                or (c.status != "active" and prev[2] is not None)
            )
            if needs_write:
                chunks_to_upsert.append(c)
            if c.status == "active" and (
                prev is None
                or prev[0][1] != c.doc_date
                or prev[0][8] != c.content_hash
                or prev[0][5] != c.title
                or prev[0][6] != c.fact
                or c.mem_id not in existing_fts_rowids
            ):
                fts_to_upsert.append(c)

        prev_ssot_meta = get_index_meta(conn, "ssot_rev", "0")
        ssot_changed = ssot_rev is not None and str(ssot_rev) != prev_ssot_meta
        cur_index_rev = max(int(get_index_meta(conn, "index_rev", "0") or "0"), read_index_rev(paths.index_rev_file))
        missing = _missing_count(conn)
        mutated = bool(has_dup_fts or get_index_meta(conn, "unembedded_active_count") != missing
                       or stale_ids or stale_fts_ids or chunks_to_upsert or fts_to_upsert or model_changed or ssot_changed
                       or fp != previous.fingerprint)

        if mutated or force_rev_bump or cur_index_rev == 0:
            conn.executemany("DELETE FROM chunks WHERE mem_id = ?", ((mid,) for mid in stale_ids))
            conn.executemany(
                """
                INSERT INTO chunks(
                    mem_id, doc_path, doc_date, section, memory_type, status,
                    title, fact, inference, content_hash, source_span, entity_ids,
                    superseded_by, valid_from, valid_until, retracted_at,
                    embed_model, dim, vec, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mem_id) DO UPDATE SET
                    doc_path=excluded.doc_path, doc_date=excluded.doc_date,
                    section=excluded.section, memory_type=excluded.memory_type,
                    status=excluded.status, title=excluded.title, fact=excluded.fact,
                    inference=excluded.inference, content_hash=excluded.content_hash,
                    source_span=excluded.source_span, entity_ids=excluded.entity_ids,
                    superseded_by=excluded.superseded_by, valid_from=excluded.valid_from,
                    valid_until=excluded.valid_until, retracted_at=excluded.retracted_at,
                    embed_model=excluded.embed_model, dim=excluded.dim,
                    vec=excluded.vec, updated_at=excluded.updated_at
                """,
                ((
                    c.mem_id, c.doc_path, c.doc_date, c.section, c.memory_type, c.status,
                    c.title, c.fact, c.inference, c.content_hash, c.source_span, c.entity_ids,
                    c.superseded_by, c.valid_from, c.valid_until, c.retracted_at,
                    embed_model_tag if resolved[c.mem_id][1] is not None else "", *resolved[c.mem_id], ts,
                ) for c in chunks_to_upsert),
            )
            conn.executemany("DELETE FROM memory_links WHERE mem_id = ?",
                             ((mid,) for mid in stale_ids + [c.mem_id for c in chunks_to_upsert]))
            conn.executemany("INSERT OR IGNORE INTO memory_links(mem_id, entity_id) VALUES (?, ?)",
                             ((c.mem_id, eid) for c in chunks_to_upsert for eid in _entity_list(c.entity_ids)))
            _sync_fts(conn, active_chunks, active_ids, existing_fts_rowids, has_dup_fts, stale_fts_ids, fts_to_upsert)
            if stale_ids or chunks_to_upsert:
                missing = _missing_count(conn)
            set_index_meta(conn, "unembedded_active_count", missing)
            set_index_meta(conn, "embed_model_tag", embed_model_tag)
            set_index_meta(conn, "embed_model_fingerprint", fp)
            if ssot_rev is not None:
                set_index_meta(conn, "ssot_rev", str(int(ssot_rev)))
            new_index_rev = cur_index_rev + 1
            set_index_meta(conn, "index_rev", str(new_index_rev))
            conn.commit()
            commit_ok = True
        else:
            conn.rollback()
            new_index_rev = cur_index_rev
            commit_ok = True

        ckpt = checkpoint_truncate(conn, retries=8, retry_delay=0.02)
    finally:
        conn.close()

    if commit_ok and read_index_rev(paths.index_rev_file) != new_index_rev:
        write_index_rev(paths.index_rev_file, new_index_rev)

    embedded_count = sum(1 for c in active_chunks if resolved[c.mem_id][1] is not None)
    return {
        "active_chunks": len(active_chunks),
        "inactive_chunks": len(inactive_chunks),
        "total_chunks": len(all_chunks),
        "embedded": embedded_count,
        "newly_embedded": newly_embedded,
        "index_rev": new_index_rev,
        "mutated": mutated,
        "wal_checkpoint": ckpt,
        "wal_busy": bool(ckpt[0] != 0),
    }
