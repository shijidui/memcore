"""Respect each source prefix while allowing independent sources past blocked inputs."""
import json
import sqlite3
from collections import deque
from typing import Any

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.collectors.models import SessionBatch
from memcore.collectors.chunking import native_ranges, portion
from memcore.ingest.pipeline import RawSessionInput, abort_status_for_exc, run_ingest_batch
from memcore.ingest.requests import InputBlocked
from memcore.ingest.slicer import Turn
from memcore.ops.status import Outcome
from memcore.providers.llm import DailyBudgetExceededError


def _load_cursors_ro(paths: VaultPaths, *, preview=False) -> dict[str, tuple[float, int, int]]:
    db_p = paths.runtime_db if paths.runtime_db.is_file() else paths.legacy_db
    if not db_p.is_file():
        if paths.cursors_snapshot.is_file():
            try:
                raw = json.loads(paths.cursors_snapshot.read_text(encoding="utf-8"))
                entries = raw.get("cursors") if isinstance(raw, dict) else {}
                return {
                    str(k): (float(v[0]), int(v[1]), int(v[2]))
                    for k, v in (entries or {}).items()
                    if isinstance(v, list) and len(v) == 3
                }
            except Exception:
                return {}
        return {}
    conn = connect_sqlite_ro(db_p, timeout=1.0, busy_ms=500, immutable=preview)
    try:
        rows = conn.execute("SELECT source_key, last_mtime, last_size, last_line FROM cursors").fetchall()
        return {str(k): (float(m), int(s), int(ln)) for k, m, s, ln in rows}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def _batch_cursor_dict(b: SessionBatch) -> dict[str, Any]:
    return {
        "source_key": b.source_key,
        "path": b.path,
        "last_mtime": b.mtime if b.cursor_mtime is None else b.cursor_mtime,
        "last_size": b.size if b.cursor_size is None else b.cursor_size,
        "last_line": b.last_line,
    }


def _batch_to_raw_session(b: SessionBatch) -> RawSessionInput:
    cur_list = b.turn_cursors or []
    turns = [
        Turn(line_no=cur_list[i][1] if i < len(cur_list) and cur_list[i][1] > 0 else (i + 1), ts=ts_s, role=role, text=txt)
        for i, (ts_s, role, txt) in enumerate(b.turns)
    ]
    default_d = b.turns[0][0][:10] if b.turns and len(b.turns[0][0]) >= 10 else ""
    return RawSessionInput(
        source_key=b.source_key, turns=turns, path=b.path,
        last_mtime=b.mtime if b.cursor_mtime is None else b.cursor_mtime,
        last_size=b.size if b.cursor_size is None else b.cursor_size,
        last_line=b.last_line, default_date=default_d,
    )


def process_queue(paths, packed, deferred, provider, registry, use_daemon, allowed,
                  max_chars, max_batches, daily_limit, backfill, git_message=""):
    pending = deque(packed)
    pending.extend([b] for b in deferred)
    results = []
    blocked = {}
    error = ""
    status = Outcome.BACKFILL if backfill else Outcome.OK
    while pending and (max_batches <= 0 or len(results) < max_batches):
        group = [b for b in pending.popleft() if b.source_key not in blocked]
        if not group:
            continue
        try:
            result = run_ingest_batch(
                paths, [_batch_to_raw_session(b) for b in group], provider, registry=registry,
                use_daemon=use_daemon, daily_token_limit=daily_limit, request_limit=max_chars, git_message=git_message,
            )
        except InputBlocked as exc:
            if len(group) > 1:
                pending.extendleft([b] for b in reversed(group))
                continue
            batch = group[0]
            ranges = list(native_ranges(batch))
            if len(ranges) > 1:
                mid = len(ranges) // 2
                left = portion(batch, ranges[0][0], ranges[mid - 1][1])
                right = portion(batch, ranges[mid][0], ranges[-1][1])
                pending.extendleft(([right], [left]))
                continue
            blocked[batch.source_key] = exc.detail
            error = "input_blocked"
            status = Outcome.PARTIAL if results else error
            continue
        except DailyBudgetExceededError:
            error = status = Outcome.BUDGET
            break
        except Exception as exc:
            error = type(exc).__name__
            status = Outcome.PARTIAL if results else abort_status_for_exc(exc)
            break
        results.append(result)
        allowed.update(result.get("written_paths", []))
        allowed.add("state/cursors.json")
        if blocked:
            status = Outcome.PARTIAL
    return results, blocked, error, status
