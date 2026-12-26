"""Backward-compatible legacy connection sync helper & offline recall evaluation runner."""

from __future__ import annotations

from memcore.platform.ipc import endpoint_exists

import json
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, now_shanghai_str
from memcore.retrieval.client import embed_via_daemon, notify_daemon_reload, pack_vec
from memcore.retrieval.recall_core import RecallHit, recall_detailed
from memcore.retrieval.tokenizer import skip_query_reason, tokenize_for_fts
from memcore.storage.index_db import sync_index_db
from memcore.storage.obs_parser import ObservationChunk, parse_observation_file


def ensure_legacy_recall_schema(conn: sqlite3.Connection, busy_ms: int = 1000) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id TEXT PRIMARY KEY,
            doc_path TEXT NOT NULL,
            doc_date TEXT NOT NULL,
            section TEXT NOT NULL,
            text TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            dim INTEGER,
            vec BLOB,
            updated_at TEXT NOT NULL,
            source_keys TEXT NOT NULL DEFAULT ''
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(chunk_id UNINDEXED, doc_date UNINDEXED, tokens, tokenize='unicode61');
        CREATE TABLE IF NOT EXISTS hook_dedup (
            conversation_id TEXT PRIMARY KEY,
            turn_seq INTEGER NOT NULL DEFAULT 0,
            last_input_hash TEXT NOT NULL,
            updated_at REAL NOT NULL,
            topic_anchor TEXT NOT NULL DEFAULT '',
            injected_ids TEXT NOT NULL DEFAULT '',
            sliding_entities_json TEXT NOT NULL DEFAULT '[]',
            injected_window_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS recall_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            client TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL,
            skip_reason TEXT NOT NULL DEFAULT '',
            cwd_matched INTEGER NOT NULL DEFAULT 0,
            policy_pruned INTEGER NOT NULL DEFAULT 0,
            rerank_ms REAL NOT NULL DEFAULT 0.0,
            elapsed_ms REAL NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 0,
            hit_ids TEXT NOT NULL DEFAULT '',
            top_fused REAL NOT NULL DEFAULT 0.0
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    conn.commit()


def sync_chunks(
    conn: sqlite3.Connection,
    profile_dir: Path | str | None = None,
    use_daemon: bool = True,
    sock_path: Path | None = None,
) -> tuple[int, int, int]:
    """Legacy connection-based chunk sync retained for backward compatibility with existing scripts."""
    paths = VaultPaths.from_dir(profile_dir)
    effective_sock = sock_path or paths.sock_path
    ensure_legacy_recall_schema(conn, busy_ms=1500)

    all_chunks: list[ObservationChunk] = []
    if paths.observations_dir.is_dir():
        for p in sorted(paths.observations_dir.glob("*.md")):
            all_chunks.extend(parse_observation_file(p, paths.root, include_inactive=False))

    existing_by_id: dict[str, tuple[str, int | None, bytes | None, str, str]] = {}
    existing_by_hash: dict[str, tuple[int, bytes]] = {}
    for cid, chash, dim, vec, src_keys, txt in conn.execute(
        "SELECT chunk_id, content_hash, dim, vec, COALESCE(source_keys, ''), text FROM chunks"
    ).fetchall():
        existing_by_id[str(cid)] = (str(chash), dim, vec, str(src_keys or ""), str(txt or ""))
        if vec is not None and dim is not None and chash not in existing_by_hash:
            existing_by_hash[str(chash)] = (int(dim), vec)

    existing_fts_ids = {str(r[0]) for r in conn.execute("SELECT chunk_id FROM chunks_fts").fetchall()}
    current_ids = {c.chunk_id for c in all_chunks}
    stale_ids = [cid for cid in existing_by_id if cid not in current_ids]
    stale_fts = [cid for cid in existing_fts_ids if cid not in current_ids]

    to_embed: list[ObservationChunk] = []
    resolved: dict[str, tuple[int | None, bytes | None]] = {}
    for c in all_chunks:
        prev = existing_by_id.get(c.chunk_id)
        if prev and prev[0] == c.content_hash and prev[2] is not None:
            resolved[c.chunk_id] = (prev[1], prev[2])
        elif c.content_hash in existing_by_hash:
            resolved[c.chunk_id] = existing_by_hash[c.content_hash]
        else:
            to_embed.append(c)

    newly_embedded = 0
    if to_embed and use_daemon:
        for i in range(0, len(to_embed), 16):
            batch = to_embed[i : i + 16]
            vecs = embed_via_daemon([c.text for c in batch], sock_path=effective_sock, is_query=False, timeout=5.0)
            if vecs:
                for c, vec in zip(batch, vecs):
                    packed = pack_vec(vec)
                    resolved[c.chunk_id] = (len(vec), packed)
                    existing_by_hash[c.content_hash] = (len(vec), packed)
                    newly_embedded += 1
            else:
                for c in batch:
                    resolved[c.chunk_id] = (None, None)
    else:
        for c in to_embed:
            resolved[c.chunk_id] = (None, None)

    ts = now_shanghai_str()
    for cid in stale_ids:
        conn.execute("DELETE FROM chunks WHERE chunk_id = ?", (cid,))
        conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))
    for cid in stale_fts:
        conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (cid,))

    for c in all_chunks:
        dim_val, vec_val = resolved[c.chunk_id]
        prev = existing_by_id.get(c.chunk_id)
        if (
            prev is None
            or prev[0] != c.content_hash
            or (prev[2] is None and vec_val is not None)
            or prev[3] != c.source_keys
            or prev[4] != c.text
        ):
            conn.execute(
                """
                INSERT INTO chunks(chunk_id, doc_path, doc_date, section, text, content_hash, dim, vec, updated_at, source_keys)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                    doc_path=excluded.doc_path, doc_date=excluded.doc_date, section=excluded.section,
                    text=excluded.text, content_hash=excluded.content_hash, dim=excluded.dim,
                    vec=excluded.vec, updated_at=excluded.updated_at, source_keys=excluded.source_keys
                """,
                (c.chunk_id, c.doc_path, c.doc_date, c.section, c.text, c.content_hash, dim_val, vec_val, ts, c.source_keys),
            )
        if prev is None or prev[0] != c.content_hash or prev[4] != c.text or c.chunk_id not in existing_fts_ids:
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (c.chunk_id,))
            conn.execute(
                "INSERT INTO chunks_fts(chunk_id, doc_date, tokens) VALUES (?, ?, ?)",
                (c.chunk_id, c.doc_date, tokenize_for_fts(c.text)),
            )
    conn.commit()
    if use_daemon and endpoint_exists(effective_sock):
        notify_daemon_reload(sock_path=effective_sock)

    embedded_count = sum(1 for c in all_chunks if resolved[c.chunk_id][1] is not None)
    return len(all_chunks), embedded_count, newly_embedded


def log_recall_event(
    db_or_conn: sqlite3.Connection | Path,
    mode: str,
    skip_reason: str,
    elapsed_ms: float,
    hits: list[RecallHit],
    busy_ms: int = 100,
) -> None:
    """Backward-compatible telemetry writer for legacy callers."""
    close_after = False
    conn: sqlite3.Connection
    try:
        if isinstance(db_or_conn, sqlite3.Connection):
            conn = db_or_conn
        else:
            if not db_or_conn.is_file():
                return
            conn = sqlite3.connect(str(db_or_conn), timeout=0.2)
            conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
            close_after = True
        hit_ids = ",".join(h.chunk_id for h in hits)
        top_fused = max((h.fused for h in hits), default=0.0)
        conn.execute(
            """
            INSERT INTO recall_logs(ts, mode, skip_reason, elapsed_ms, hit_count, hit_ids, top_fused)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (now_shanghai_str(), mode, skip_reason, round(float(elapsed_ms), 2), len(hits), hit_ids, round(top_fused, 4)),
        )
        conn.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        if close_after:
            try:
                conn.close()
            except Exception:
                pass


def _run_cases_against_dir(
    cases: list[dict[str, Any]],
    use_daemon: bool,
    profile_dir: Path,
    sock_path: Path,
    label_prefix: str = "",
) -> tuple[int, int]:
    passed = 0
    total = len(cases)
    for idx, case in enumerate(cases, 1):
        name = case["name"]
        q = case["query"]
        expect_skip = bool(case.get("expect_skip", False))
        reason = skip_query_reason(q)
        actual_skip = bool(reason)

        ok = True
        detail = ""
        if actual_skip != expect_skip:
            ok = False
            detail = f"expect_skip={expect_skip} got actual_skip={actual_skip} (reason={reason!r})"
        elif not expect_skip:
            t0 = time.perf_counter()
            hits, mode = recall_detailed(
                q,
                top_k=int(case.get("top_k", 3)),
                timeout=0.5,
                use_daemon=use_daemon,
                profile_dir=profile_dir,
                sock_path=sock_path,
            )
            dt_ms = (time.perf_counter() - t0) * 1000
            min_hits = int(case.get("min_hits", 0))
            max_hits = case.get("max_hits")
            if len(hits) < min_hits:
                ok = False
                detail = f"hits={len(hits)} < min_hits={min_hits} mode={mode}"
            if ok and max_hits is not None and len(hits) > int(max_hits):
                ok = False
                detail = f"false_positive hits={len(hits)} > max_hits={max_hits}: {[h.text[:30] for h in hits]}"
            any_sub = case.get("expect_any_substr") or []
            if ok and any_sub:
                joined = "\n".join(f"{h.doc_date} {h.text}" for h in hits)
                if not any(s in joined for s in any_sub):
                    ok = False
                    detail = f"missing any of {any_sub} in {[h.doc_date + ':' + h.text[:35] for h in hits]}"
            forbid_sub = case.get("forbid_substr") or []
            if ok and forbid_sub:
                joined = "\n".join(f"{h.doc_date} {h.text}" for h in hits)
                bad = [s for s in forbid_sub if s in joined]
                if bad:
                    ok = False
                    detail = f"forbidden substr present: {bad}"
            if ok:
                detail = f"mode={mode} hits={len(hits)} {dt_ms:.1f}ms"
        else:
            expect_reason = case.get("expect_reason")
            if expect_reason and reason != expect_reason:
                ok = False
                detail = f"expect_reason={expect_reason!r} got {reason!r}"
            else:
                detail = f"skipped({reason})"

        tag = "PASS" if ok else "FAIL"
        if ok:
            passed += 1
        prefix = f"[{label_prefix}] " if label_prefix else ""
        print(f"[{tag}] {prefix}#{idx:02d} {name}: {detail}")
    return passed, total


def run_eval_cases(
    eval_path: Path,
    use_daemon: bool = True,
    profile_dir: Path | str | None = None,
    sock_path: Path | None = None,
) -> tuple[int, int]:
    paths = VaultPaths.from_dir(profile_dir)
    effective_sock = sock_path or paths.sock_path
    raw_data = json.loads(eval_path.read_text(encoding="utf-8"))
    if isinstance(raw_data, list):
        passed, total = _run_cases_against_dir(raw_data, use_daemon, paths.root, effective_sock)
        print(f"[eval] passed={passed}/{total}")
        return passed, total

    total_passed = 0
    total_cases = 0

    fixture_section = raw_data.get("fixture_eval")
    if isinstance(fixture_section, dict):
        obs_files: dict[str, str] = fixture_section.get("observations") or {}
        f_cases: list[dict[str, Any]] = fixture_section.get("cases") or []
        with tempfile.TemporaryDirectory(prefix="mem_eval_fix_") as tmp_s:
            tmp_paths = VaultPaths.from_dir(tmp_s)
            tmp_paths.observations_dir.mkdir(parents=True, exist_ok=True)
            tmp_paths.index_dir.mkdir(parents=True, exist_ok=True)
            for fname, content in obs_files.items():
                (tmp_paths.observations_dir / fname).write_text(content, encoding="utf-8")
            sync_index_db(tmp_paths, use_daemon=use_daemon, sock_path=effective_sock)
            p1, t1 = _run_cases_against_dir(f_cases, use_daemon, tmp_paths.root, effective_sock, label_prefix="fixture")
            total_passed += p1
            total_cases += t1

    live_cases = raw_data.get("live_cases")
    if isinstance(live_cases, list) and live_cases:
        p2, t2 = _run_cases_against_dir(live_cases, use_daemon, paths.root, effective_sock, label_prefix="live")
        total_passed += p2
        total_cases += t2

    print(f"[eval] passed={total_passed}/{total_cases}")
    return total_passed, total_cases
