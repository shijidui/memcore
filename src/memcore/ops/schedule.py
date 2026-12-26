"""Schedule decisions, independent of batch execution."""
from __future__ import annotations

from memcore.timeutil import vault_clock, now_local, resolve_vault_tz, as_local

import sqlite3
from datetime import datetime, timedelta
from memcore.config import VaultPaths, connect_sqlite_ro


def _read_last_success_run(paths: VaultPaths) -> datetime | None:
    db_p = paths.runtime_db if paths.runtime_db.is_file() else paths.legacy_db
    if not db_p.is_file():
        return None
    conn = connect_sqlite_ro(db_p, timeout=0.5, busy_ms=300)
    try:
        row = conn.execute(
            "SELECT run_at FROM runs WHERE status IN ('ok', 'noop', 'backfill') "
            "AND COALESCE(summary, '') != 'dirty_managed_tree' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row and row[0]:
            return datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=resolve_vault_tz())
    except (sqlite3.Error, ValueError):
        return None
    finally:
        conn.close()
    return None


@vault_clock
def should_run_hourly_check(
    paths: VaultPaths,
    now_dt: datetime | None = None,
    min_interval_hours: float = 20.0,
) -> tuple[bool, str]:
    """Decide in <50ms whether a 3600s launchd wake-up should trigger nightly extraction."""
    now = as_local(now_dt) if now_dt else now_local()
    last_dt = _read_last_success_run(paths)
    if last_dt is None:
        return True, "no_previous_run"
    age_h = (now.timestamp() - last_dt.timestamp()) / 3600.0
    threshold = max(24.0, float(min_interval_hours))
    if age_h >= threshold:
        return True, f"elapsed_{age_h:.1f}h>={threshold:.1f}h"
    anchor = last_dt.replace(hour=23, minute=30, second=0, microsecond=0)
    next_win = anchor if last_dt < anchor else (anchor + timedelta(days=1))
    if now >= next_win and age_h >= 6.0:
        return True, "nightly_window_2330_reached"
    return False, f"already_ran_{age_h:.1f}h_ago"
