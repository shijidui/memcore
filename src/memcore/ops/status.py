"""Shared durable nightly outcomes. Unknown failures never report PASS."""
from enum import StrEnum
from memcore.config import connect_sqlite_ro, now_shanghai_str
from memcore.storage.runtime_db import open_runtime_db


class Outcome(StrEnum):
    OK = "ok"
    BACKFILL = "backfill"
    NOOP = "noop"
    NETWORK = "network_backoff"
    BUDGET = "daily_budget_exceeded"
    ERROR = "error"
    PARTIAL = "partial_error"
    STAGE1 = "stage1_fail_closed"
    NLI = "nli_fail_closed"
    RECONCILE = "reconcile_fail_closed"
    DIRTY = "dirty_managed_tree"
    SYNC = "git_sync_failed"


def health(status, stale=False, alert=False):
    if alert:
        return "FAIL"
    if status in (Outcome.NETWORK, Outcome.BUDGET):
        return "WARN"
    if status not in (Outcome.OK, Outcome.NOOP, Outcome.BACKFILL):
        return "FAIL"
    return "WARN" if stale else "PASS"


def sync_pending(paths):
    if not paths.runtime_db.is_file():
        return False
    db = connect_sqlite_ro(paths.runtime_db)
    try:
        return bool(db.execute("SELECT 1 FROM meta WHERE key='sync_pending' AND value='1'").fetchone())
    finally:
        db.close()


def set_sync_pending(paths, pending: bool):
    """Update backup status without inventing a successful nightly run."""
    if not pending and not paths.runtime_db.is_file():
        return
    db = open_runtime_db(paths.runtime_db)
    try:
        if pending:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('sync_pending','1')")
        else:
            db.execute("DELETE FROM meta WHERE key='sync_pending'")
        db.commit()
    finally:
        db.close()


def record(paths, status, summary="", sync=None):
    db = open_runtime_db(paths.runtime_db)
    try:
        suspended = sync and sync.get("skipped_reason") in ("git_disabled", "auto_commit_disabled", "auto_push_disabled")
        if sync is not None and not suspended:
            if not sync.get("ok"):
                db.execute("INSERT OR REPLACE INTO meta VALUES ('sync_pending','1')")
            elif sync.get("pushed") or sync.get("committed") or sync.get("skipped_reason") == "nothing_to_commit":
                db.execute("DELETE FROM meta WHERE key='sync_pending'")
        pending = db.execute("SELECT 1 FROM meta WHERE key='sync_pending'").fetchone()
        if pending and not suspended and health(status) == "PASS" and summary != "dirty_managed_tree":
            status = Outcome.SYNC
        db.execute("INSERT INTO runs(run_at,turns_extracted,status,summary) VALUES (?,0,?,?)",
                   (now_shanghai_str(), status, summary[:200]))
        db.commit()
        return status
    finally:
        db.close()
