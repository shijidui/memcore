"""Idempotent lossless migration from legacy single `.index/memory.sqlite` to dual DBs."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from memcore.config import MODEL_TAG, VaultPaths, connect_sqlite_ro, source_type_from_key
from memcore.retrieval.tokenizer import strip_provenance_comments, tokenize_for_fts
from memcore.storage.index_db import (
    checkpoint_truncate,
    ensure_index_schema,
    get_index_meta,
    read_index_rev,
    set_index_meta,
    write_index_rev,
)
from memcore.storage.obs_parser import (
    compose_searchable_text,
    parse_inline_metadata,
    split_title_fact_inference,
)
from memcore.storage.runtime_db import open_runtime_db


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def migrate_legacy_single_db(vault_dir: Path | str) -> dict[str, Any]:
    """Losslessly & idempotently split `.index/memory.sqlite` into `index.sqlite` + `runtime.sqlite`.

    Leaves legacy `memory.sqlite` untouched on disk for instant rollback.
    """
    paths = VaultPaths.from_dir(vault_dir)
    if not paths.legacy_db.is_file():
        raise FileNotFoundError(f"Legacy database not found: {paths.legacy_db}")

    paths.index_dir.mkdir(parents=True, exist_ok=True)
    src = connect_sqlite_ro(paths.legacy_db, timeout=2.0, busy_ms=500)
    idx_conn = sqlite3.connect(str(paths.index_db), timeout=5.0)
    rt_conn = open_runtime_db(paths.runtime_db, timeout=5.0, busy_ms=1500)

    stats: dict[str, Any] = {
        "chunks": 0,
        "chunks_fts": 0,
        "cursors": 0,
        "hook_dedup": 0,
        "recall_logs": 0,
        "runs": 0,
        "index_rev": 0,
    }

    try:
        ensure_index_schema(idx_conn, busy_ms=1500, embed_model_tag=MODEL_TAG)

        # 1. Cold index: chunks + chunks_fts
        if _table_exists(src, "chunks"):
            cols = _table_columns(src, "chunks")
            src_col = "source_keys" if "source_keys" in cols else "''"
            rows = src.execute(
                f"SELECT chunk_id, doc_path, doc_date, section, text, content_hash, dim, vec, updated_at, {src_col} FROM chunks"
            ).fetchall()
            active_rows: list[tuple[str, str, str]] = []
            for cid, doc_path, doc_date, section, raw_text, chash, dim, vec, updated_at, src_keys in rows:
                text_s = str(raw_text or "")
                meta = parse_inline_metadata(text_s, str(doc_date or ""))
                clean_text, parsed_src = strip_provenance_comments(text_s)
                merged_src = str(src_keys or "") or parsed_src
                title, pure_fact, inference = split_title_fact_inference(clean_text)
                idx_conn.execute(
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
                    (
                        str(cid), str(doc_path), str(doc_date), str(section),
                        meta["memory_type"], meta["status"], title, pure_fact, inference,
                        str(chash), merged_src, meta["entity_ids"], meta["superseded_by"],
                        meta["valid_from"], meta["valid_until"], meta["retracted_at"],
                        MODEL_TAG if vec is not None else "", dim, vec, str(updated_at),
                    ),
                )
                if meta["status"] == "active":
                    active_rows.append((str(cid), str(doc_date), tokenize_for_fts(compose_searchable_text(title, pure_fact))))

            idx_conn.execute("DELETE FROM chunks_fts")
            idx_conn.executemany(
                "INSERT INTO chunks_fts(mem_id, doc_date, tokens) VALUES (?, ?, ?)",
                active_rows,
            )
            stats["chunks"] = len(rows)
            stats["chunks_fts"] = len(active_rows)

        # 2. Operational meta -> both runtime.sqlite and index.sqlite where applicable
        if _table_exists(src, "meta"):
            for k, v in src.execute("SELECT key, value FROM meta").fetchall():
                rt_conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(k), str(v)),
                )

        # Bump or preserve index_rev (ensure >= 1 after migration)
        cur_rev = max(int(get_index_meta(idx_conn, "index_rev", "0") or "0"), read_index_rev(paths.index_rev_file))
        new_rev = cur_rev if cur_rev >= 1 else 1
        set_index_meta(idx_conn, "embed_model_tag", MODEL_TAG)
        set_index_meta(idx_conn, "index_rev", str(new_rev))
        idx_conn.commit()
        stats["wal_checkpoint"] = checkpoint_truncate(idx_conn)
        stats["index_rev"] = new_rev

        # 3. Hot runtime: cursors (normalized source_type via PREFIX_TO_SOURCE_TYPE)
        if _table_exists(src, "cursors"):
            for skey, _stype, cpath, lm, ls, ll, upd in src.execute(
                "SELECT source_key, source_type, path, last_mtime, last_size, last_line, updated_at FROM cursors"
            ).fetchall():
                norm_type = source_type_from_key(str(skey))
                rt_conn.execute(
                    """
                    INSERT INTO cursors(source_key, source_type, path, last_mtime, last_size, last_line, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        source_type=excluded.source_type, path=excluded.path,
                        last_mtime=excluded.last_mtime, last_size=excluded.last_size,
                        last_line=excluded.last_line, updated_at=excluded.updated_at
                    """,
                    (str(skey), norm_type, str(cpath or ""), float(lm), int(ls), int(ll), str(upd)),
                )
            stats["cursors"] = rt_conn.execute("SELECT count(*) FROM cursors").fetchone()[0]

        # 4. Hot runtime: hook_dedup
        if _table_exists(src, "hook_dedup"):
            cols = _table_columns(src, "hook_dedup")
            ta_col = "topic_anchor" if "topic_anchor" in cols else "''"
            inj_col = "injected_ids" if "injected_ids" in cols else "''"
            for cid, lhash, upd, ta, inj in src.execute(
                f"SELECT conversation_id, last_input_hash, updated_at, {ta_col}, {inj_col} FROM hook_dedup"
            ).fetchall():
                rt_conn.execute(
                    """
                    INSERT INTO hook_dedup(
                        conversation_id, turn_seq, last_input_hash, updated_at,
                        topic_anchor, injected_ids, sliding_entities_json, injected_window_json
                    )
                    VALUES (?, 1, ?, ?, ?, ?, '[]', '{}')
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        last_input_hash=excluded.last_input_hash,
                        updated_at=excluded.updated_at,
                        topic_anchor=excluded.topic_anchor,
                        injected_ids=excluded.injected_ids
                    """,
                    (str(cid), str(lhash), float(upd), str(ta or ""), str(inj or "")),
                )
            stats["hook_dedup"] = rt_conn.execute("SELECT count(*) FROM hook_dedup").fetchone()[0]

        # 5. Hot runtime: recall_logs (preserve original id for idempotency)
        if _table_exists(src, "recall_logs"):
            for rid, ts, mode, sreason, ems, hcnt, hids, tfused in src.execute(
                "SELECT id, ts, mode, skip_reason, elapsed_ms, hit_count, hit_ids, top_fused FROM recall_logs"
            ).fetchall():
                rt_conn.execute(
                    """
                    INSERT OR IGNORE INTO recall_logs(
                        id, ts, client, mode, skip_reason, cwd_matched, policy_pruned,
                        rerank_ms, elapsed_ms, hit_count, hit_ids, top_fused
                    )
                    VALUES (?, ?, '', ?, ?, 0, 0, 0.0, ?, ?, ?, ?)
                    """,
                    (int(rid), str(ts), str(mode), str(sreason or ""), float(ems), int(hcnt), str(hids or ""), float(tfused)),
                )
            stats["recall_logs"] = rt_conn.execute("SELECT count(*) FROM recall_logs").fetchone()[0]

        # 6. Hot runtime: runs (preserve original id for idempotency)
        if _table_exists(src, "runs"):
            rcols = _table_columns(src, "runs")
            cl_c = "claude_files" if "claude_files" in rcols else "0"
            gm_c = "gemini_files" if "gemini_files" in rcols else "0"
            cx_c = "codex_files" if "codex_files" in rcols else "0"
            for rid, rat, agy_f, dsh_f, cl_f, gm_f, cx_f, turns, st, summ in src.execute(
                f"SELECT id, run_at, agy_files, dsh_files, {cl_c}, {gm_c}, {cx_c}, turns_extracted, status, summary FROM runs"
            ).fetchall():
                rt_conn.execute(
                    """
                    INSERT OR IGNORE INTO runs(
                        id, run_at, agy_files, dsh_files, claude_files, gemini_files, codex_files,
                        turns_extracted, status, summary
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (int(rid), str(rat), int(agy_f or 0), int(dsh_f or 0), int(cl_f or 0), int(gm_f or 0), int(cx_f or 0), int(turns or 0), str(st or "ok"), str(summ or "")),
                )
            stats["runs"] = rt_conn.execute("SELECT count(*) FROM runs").fetchone()[0]

        rt_conn.commit()
    finally:
        src.close()
        idx_conn.close()
        rt_conn.close()

    write_index_rev(paths.index_rev_file, stats["index_rev"])
    return stats
