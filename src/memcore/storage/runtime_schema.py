"""Schema DDL and snapshot/pruning helpers for `.index/runtime.sqlite`."""

from __future__ import annotations

from memcore.timeutil import now_local

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

from memcore.config import (
    RUNTIME_SCHEMA_VERSION,
    atomic_write_text,
    now_shanghai_str,
    source_type_from_key,
)

RUNTIME_DDL_SQL = """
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
CREATE INDEX IF NOT EXISTS idx_recall_logs_ts ON recall_logs(ts);

CREATE TABLE IF NOT EXISTS hook_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    client TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL DEFAULT '',
    error_type TEXT NOT NULL,
    missing_fields TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_hook_errors_ts ON hook_errors(ts);

CREATE TABLE IF NOT EXISTS cursors (
    source_key TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    last_mtime REAL NOT NULL,
    last_size INTEGER NOT NULL,
    last_line INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    agy_files INTEGER DEFAULT 0,
    dsh_files INTEGER DEFAULT 0,
    claude_files INTEGER DEFAULT 0,
    gemini_files INTEGER DEFAULT 0,
    codex_files INTEGER DEFAULT 0,
    turns_extracted INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    summary TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_cny REAL NOT NULL DEFAULT 0.0,
    rejected_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS hallucination_rejects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    candidate_hash TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def ensure_runtime_schema(conn: sqlite3.Connection, busy_ms: int = 1000) -> None:
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if ver >= RUNTIME_SCHEMA_VERSION:
        return
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(RUNTIME_DDL_SQL)
    conn.execute(f"PRAGMA user_version = {RUNTIME_SCHEMA_VERSION}")
    conn.commit()


def restore_cursors_from_snapshot(conn: sqlite3.Connection, snapshot_path: Path, *, force=False, conflicts=None) -> int:
    """Restore cursors from `state/cursors.json` using canonical PREFIX_TO_SOURCE_TYPE mapping."""
    if not snapshot_path.is_file():
        return 0
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    raw_cursors = data.get("cursors") if isinstance(data, dict) else None
    if not isinstance(raw_cursors, dict):
        return 0

    ts = now_shanghai_str()
    restored = 0
    for source_key, triple in raw_cursors.items():
        if not isinstance(source_key, str) or not isinstance(triple, (list, tuple)) or len(triple) < 3:
            continue
        existing = conn.execute(
            "SELECT last_mtime,last_size,last_line FROM cursors WHERE source_key=?", (source_key,)
        ).fetchone()
        progress = (float(triple[0]), int(triple[1]), int(triple[2]))
        if existing and not force and (progress <= tuple(existing) or progress[2] < existing[2]):
            if conflicts is not None and progress != tuple(existing):
                conflicts.append(source_key)
            continue
        src_type = source_type_from_key(source_key)
        conn.execute(
            """
            INSERT INTO cursors(source_key, source_type, path, last_mtime, last_size, last_line, updated_at)
            VALUES (?, ?, '', ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                source_type=excluded.source_type,
                last_mtime=excluded.last_mtime,
                last_size=excluded.last_size,
                last_line=excluded.last_line,
                updated_at=excluded.updated_at
            """,
            (source_key, src_type, float(triple[0]), int(triple[1]), int(triple[2]), ts),
        )
        restored += 1
    conn.commit()
    return restored


def export_cursors_snapshot(conn: sqlite3.Connection, snapshot_path: Path, *, capture=None) -> int:
    """Atomically export deterministic path-free `state/cursors.json`."""
    rows = conn.execute(
        "SELECT source_key, last_mtime, last_size, last_line FROM cursors ORDER BY source_key ASC"
    ).fetchall()
    payload = {
        "schema_version": 2,
        "cursors": {str(k): [float(m), int(s), int(ln)] for k, m, s, ln in rows},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    atomic_write_text(snapshot_path, text, mode=0o600)
    if capture is not None:
        capture.append(text)
    return len(rows)


def prune_old_logs(conn: sqlite3.Connection, days: int = 30) -> tuple[int, int]:
    """Expire recall, idle session state, and past-day prompt holds on a dedicated connection."""
    if days <= 0:
        raise ValueError("retention days must be positive")
    now = now_local()
    cutoff = now - timedelta(days=days)
    today_prefix = now.date().isoformat()
    with conn:
        recall = conn.execute(
            "DELETE FROM recall_logs WHERE ts < ?", (cutoff.strftime("%Y-%m-%d %H:%M:%S"),)
        ).rowcount
        dedup = conn.execute(
            "DELETE FROM hook_dedup WHERE updated_at < ?", (cutoff.timestamp(),)
        ).rowcount
        conn.execute(
            "DELETE FROM meta WHERE key LIKE 'prompt_hold:%' AND substr(key, 13, 10) < ?",
            (today_prefix,),
        )
    return recall, dedup
