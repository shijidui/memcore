"""Hot write database `.index/runtime.sqlite` with single-connection hook sessions."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from memcore.config import now_shanghai_str
from memcore.storage.runtime_schema import (
    ensure_runtime_schema,
    export_cursors_snapshot,
    prune_old_logs,
    restore_cursors_from_snapshot,
)


def open_runtime_db(db_path: Path, timeout: float = 0.5, busy_ms: int = 1000) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        ensure_runtime_schema(conn, busy_ms=busy_ms)
    except Exception:
        conn.close()
        raise
    return conn


class RuntimeSession:
    """Single-connection context manager for one Hook turn against `runtime.sqlite`."""

    def __init__(self, db_path: Path, timeout: float = 0.25, busy_ms: int = 120) -> None:
        self.db_path = db_path
        self.timeout = timeout
        self.busy_ms = busy_ms
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> RuntimeSession:
        self.conn = open_runtime_db(self.db_path, timeout=self.timeout, busy_ms=self.busy_ms)
        return self

    def __exit__(self, _exc_type: object, _exc_val: object, _exc_tb: object) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None

    def get_dedup(self, conversation_id: str) -> dict[str, Any] | None:
        assert self.conn is not None
        row = self.conn.execute(
            """
            SELECT turn_seq, last_input_hash, updated_at, topic_anchor,
                   injected_ids, sliding_entities_json, injected_window_json
            FROM hook_dedup WHERE conversation_id = ?
            """,
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "turn_seq": int(row[0] or 0),
            "last_input_hash": str(row[1] or ""),
            "updated_at": float(row[2] or 0.0),
            "topic_anchor": str(row[3] or ""),
            "injected_ids": str(row[4] or ""),
            "sliding_entities_json": str(row[5] or "[]"),
            "injected_window_json": str(row[6] or "{}"),
        }

    def upsert_dedup(
        self,
        conversation_id: str,
        turn_seq: int,
        last_input_hash: str,
        topic_anchor: str,
        injected_ids: str,
        sliding_entities_json: str = "[]",
        injected_window_json: str = "{}",
        updated_at: float | None = None,
    ) -> None:
        assert self.conn is not None
        ts = time.time() if updated_at is None else float(updated_at)
        self.conn.execute(
            """
            INSERT INTO hook_dedup(
                conversation_id, turn_seq, last_input_hash, updated_at,
                topic_anchor, injected_ids, sliding_entities_json, injected_window_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                turn_seq=excluded.turn_seq,
                last_input_hash=excluded.last_input_hash,
                updated_at=excluded.updated_at,
                topic_anchor=excluded.topic_anchor,
                injected_ids=excluded.injected_ids,
                sliding_entities_json=excluded.sliding_entities_json,
                injected_window_json=excluded.injected_window_json
            """,
            (
                conversation_id,
                int(turn_seq),
                last_input_hash,
                ts,
                topic_anchor,
                injected_ids,
                sliding_entities_json,
                injected_window_json,
            ),
        )

    def insert_recall_log(
        self,
        mode: str,
        skip_reason: str,
        elapsed_ms: float,
        hit_count: int,
        hit_ids: str,
        top_fused: float,
        client: str = "",
        cwd_matched: bool = False,
        policy_pruned: int = 0,
        rerank_ms: float = 0.0,
    ) -> None:
        assert self.conn is not None
        self.conn.execute(
            """
            INSERT INTO recall_logs(
                ts, client, mode, skip_reason, cwd_matched, policy_pruned,
                rerank_ms, elapsed_ms, hit_count, hit_ids, top_fused
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_shanghai_str(),
                str(client or ""),
                mode,
                skip_reason,
                1 if cwd_matched else 0,
                int(policy_pruned),
                round(float(rerank_ms), 2),
                round(float(elapsed_ms), 2),
                int(hit_count),
                hit_ids,
                round(float(top_fused), 4),
            ),
        )

    def insert_hook_error(
        self,
        client: str,
        event: str,
        error_type: str,
        missing_fields: list[str] | None = None,
        detail: str = "",
    ) -> None:
        """Record metadata-only hook exception without ever storing raw user query text."""
        assert self.conn is not None
        fields_str = ",".join(sorted({str(f).strip() for f in (missing_fields or []) if str(f).strip()}))
        safe_detail = str(detail or "").replace("\n", " ").strip()[:160]
        self.conn.execute(
            """
            INSERT INTO hook_errors(ts, client, event, error_type, missing_fields, detail)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                now_shanghai_str(),
                str(client or ""),
                str(event or ""),
                str(error_type or "Exception")[:80],
                fields_str[:160],
                safe_detail,
            ),
        )

    def commit(self) -> None:
        assert self.conn is not None
        self.conn.commit()


def log_hook_error(
    runtime_db: Path,
    client: str,
    event: str,
    error_type: str,
    missing_fields: list[str] | None = None,
    detail: str = "",
) -> None:
    try:
        with RuntimeSession(runtime_db, timeout=0.2, busy_ms=80) as sess:
            sess.insert_hook_error(
                client=client,
                event=event,
                error_type=error_type,
                missing_fields=missing_fields,
                detail=detail,
            )
            sess.commit()
    except Exception:
        pass


__all__ = [
    "RuntimeSession",
    "ensure_runtime_schema",
    "export_cursors_snapshot",
    "log_hook_error",
    "open_runtime_db",
    "prune_old_logs",
    "restore_cursors_from_snapshot",
]
