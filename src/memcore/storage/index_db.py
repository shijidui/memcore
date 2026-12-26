"""Cold index database `.index/index.sqlite` schema, checkpointing, and 8-byte `.index/index.rev` sentinel."""

from __future__ import annotations

import sqlite3
import struct
import time
from pathlib import Path
from typing import Any

from memcore.config import INDEX_SCHEMA_VERSION, MODEL_TAG, atomic_write_bytes, connect_sqlite_ro

INDEX_DDL_SQL = """
CREATE TABLE IF NOT EXISTS chunks (
    mem_id TEXT PRIMARY KEY,
    doc_path TEXT NOT NULL,
    doc_date TEXT NOT NULL,
    section TEXT NOT NULL,
    memory_type TEXT NOT NULL DEFAULT 'legacy_untyped',
    status TEXT NOT NULL DEFAULT 'active',
    title TEXT NOT NULL DEFAULT '',
    fact TEXT NOT NULL,
    inference TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL,
    source_span TEXT NOT NULL DEFAULT '',
    entity_ids TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '',
    valid_from TEXT NOT NULL DEFAULT '',
    valid_until TEXT NOT NULL DEFAULT '',
    retracted_at TEXT NOT NULL DEFAULT '',
    embed_model TEXT NOT NULL DEFAULT '',
    dim INTEGER,
    vec BLOB,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_status_date ON chunks(status, doc_date);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
USING fts5(mem_id UNINDEXED, doc_date UNINDEXED, tokens, tokenize='unicode61');

CREATE TABLE IF NOT EXISTS memory_links (
    mem_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    PRIMARY KEY(mem_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_links_entity ON memory_links(entity_id);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def read_index_rev(rev_path: Path) -> int:
    """Read the 8-byte monotonic `.index/index.rev` sentinel (0 when missing)."""
    try:
        raw = rev_path.read_bytes()
    except OSError:
        return 0
    if not raw:
        return 0
    try:
        text = raw.decode("ascii").strip()
        if text.isdigit():
            return int(text)
    except UnicodeDecodeError:
        pass
    if len(raw) == 8:
        return int(struct.unpack(">Q", raw)[0])
    return 0


def write_index_rev(rev_path: Path, rev: int) -> None:
    """Atomically write exact 8-byte `.index/index.rev` sentinel via `os.replace`."""
    rev_int = max(0, int(rev))
    data = f"{rev_int:08d}".encode("ascii") if rev_int < 100_000_000 else struct.pack(">Q", rev_int)
    atomic_write_bytes(rev_path, data, mode=0o600)


def ensure_index_schema(
    conn: sqlite3.Connection,
    busy_ms: int = 1500,
    embed_model_tag: str = MODEL_TAG,
) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    if ver >= INDEX_SCHEMA_VERSION:
        return

    conn.executescript(INDEX_DDL_SQL)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('embed_model_tag', ?)",
        (embed_model_tag,),
    )
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('ssot_rev', '0')")
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('index_rev', '0')")
    conn.execute(f"PRAGMA user_version = {INDEX_SCHEMA_VERSION}")
    conn.commit()


def open_index_ro(db_path: Path, timeout: float = 0.25, busy_ms: int = 120) -> sqlite3.Connection:
    return connect_sqlite_ro(db_path, timeout=timeout, busy_ms=busy_ms)


def checkpoint_truncate(
    conn: sqlite3.Connection,
    retries: int = 5,
    retry_delay: float = 0.01,
) -> tuple[int, int, int]:
    """Run `PRAGMA wal_checkpoint(TRUNCATE)` so `index.sqlite-wal` physically truncates to 0B."""
    last = (1, 0, 0)
    for attempt in range(max(1, retries)):
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row is not None:
            last = (int(row[0]), int(row[1]), int(row[2]))
            if last[0] == 0:
                return last
        if attempt + 1 < retries:
            time.sleep(retry_delay)
    return last


def get_index_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row and row[0] is not None else default
    except sqlite3.OperationalError:
        return default


def set_index_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def sync_index_db(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from memcore.storage.index_sync import sync_index_db as _sync

    return _sync(*args, **kwargs)


def migrate_legacy_single_db(vault_dir: Path | str) -> dict[str, Any]:
    from memcore.storage.migrate_legacy import migrate_legacy_single_db as _migrate

    return _migrate(vault_dir)
