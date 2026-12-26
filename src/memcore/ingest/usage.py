"""Persist failed-call usage independently of the source transaction."""

from __future__ import annotations

from memcore.timeutil import now_local
from typing import Any

from memcore.config import VaultPaths, now_shanghai_str
from memcore.providers.reservation import settle
from memcore.storage.runtime_db import open_runtime_db


def _run_timestamp_for_day(day: str, explicit_today: str | None) -> str:
    # Settle against the admission day even if a request spans midnight.
    return f"{day} {now_local().strftime('%H:%M:%S')}"


def _record_aborted_run(
    paths: VaultPaths,
    usage: dict[str, Any],
    status: str,
    summary: str,
    rejected_count: int = 0,
    day: str | None = None,
    explicit_today: str | None = None,
    reservation=None,
) -> None:
    conn = open_runtime_db(paths.runtime_db, timeout=5.0, busy_ms=1500)
    try:
        ts = _run_timestamp_for_day(day, explicit_today) if day else now_shanghai_str()
        conn.execute(
            """
            INSERT INTO runs(
                run_at, turns_extracted, status, summary,
                prompt_tokens, completion_tokens, cache_hit_tokens, estimated_cost_cny, rejected_count
            )
            VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                status,
                summary if status == "input_blocked" else summary[:200],
                int(usage.get("prompt_tokens", 0)),
                int(usage.get("completion_tokens", 0)),
                int(usage.get("cache_hit_tokens", 0)),
                float(usage.get("estimated_cost_cny", 0.0)),
                int(rejected_count),
            ),
        )
        settle(conn, reservation, usage["prompt_tokens"])
        conn.commit()
    finally:
        conn.close()
