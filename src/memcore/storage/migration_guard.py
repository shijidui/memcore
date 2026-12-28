"""Classify legacy split destinations under the vault lock, before opening them for writes."""
from __future__ import annotations

import sqlite3
from contextlib import closing

from memcore.config import INDEX_SCHEMA_VERSION, RUNTIME_SCHEMA_VERSION, connect_sqlite_ro
from memcore.storage.batch import manifest
from memcore.storage.index_db import INDEX_DDL_SQL, read_index_rev, write_index_rev
from memcore.storage.runtime_schema import RUNTIME_DDL_SQL

RECEIPT = "legacy_split_id"
COLD = ("chunks", "chunks_fts", "memory_links")
HOT = ("cursors", "hook_dedup", "recall_logs", "runs", "hook_errors", "hallucination_rejects")


class UnsafeSplit(ValueError):
    """Static messages only. Never include cached data in CLI errors."""


def _inspect(path, cold):
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(p.is_symlink() for p in sidecars):
        raise UnsafeSplit("linked SQLite sidecar")
    if not path.is_file() or not path.stat().st_size:
        if path.exists() and not path.is_file() or any(p.exists() for p in sidecars):
            raise UnsafeSplit("invalid destination or orphan SQLite sidecar")
        return None
    tables = COLD if cold else HOT
    with closing(connect_sqlite_ro(path)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise UnsafeSplit("damaged destination")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if not version and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            return None
        if version != (INDEX_SCHEMA_VERSION if cold else RUNTIME_SCHEMA_VERSION):
            raise UnsafeSplit("unknown destination schema")
        with closing(sqlite3.connect(":memory:")) as template:
            template.executescript(INDEX_DDL_SQL if cold else RUNTIME_DDL_SQL)
            schema = "SELECT type,name FROM sqlite_master WHERE type != 'index'"
            if set(db.execute(schema)) != set(template.execute(schema)):
                raise UnsafeSplit("unexpected destination objects")
            for table in (*tables, "meta"):
                sql = f"PRAGMA table_info({table})"
                if db.execute(sql).fetchall() != template.execute(sql).fetchall():
                    raise UnsafeSplit("incomplete destination schema")
        counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}
        if cold:
            active = db.execute("SELECT count(*) FROM chunks WHERE status='active'").fetchone()[0]
            if active != counts["chunks_fts"] or db.execute(
                "SELECT mem_id FROM chunks WHERE status='active' EXCEPT SELECT mem_id FROM chunks_fts LIMIT 1"
            ).fetchone():
                raise UnsafeSplit("inconsistent FTS index")
        keys = "('index_rev','ssot_rev','embed_model_tag','legacy_split_id')"
        meta = dict(db.execute(f"SELECT key,value FROM meta WHERE key IN {keys}"))
        if db.execute(f"SELECT 1 FROM meta WHERE key NOT IN {keys} LIMIT 1").fetchone():
            meta["other"] = True
        return counts, meta


def require_empty(cold, hot):
    """Recheck under both SQLite write locks. Hooks can write without VaultWriteLock."""
    for db, tables in ((cold, COLD), (hot, HOT)):
        if any(db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in tables):
            raise UnsafeSplit("destination populated")
    if hot.execute("SELECT 1 FROM meta LIMIT 1").fetchone():
        raise UnsafeSplit("runtime metadata exists")
    meta = dict(cold.execute("SELECT key,value FROM meta"))
    if not _pristine(meta):
        raise UnsafeSplit("index metadata exists")


def _pristine(meta):
    return (meta.get("index_rev") == meta.get("ssot_rev") == "0"
            and set(meta) == {"index_rev", "ssot_rev", "embed_model_tag"})


def existing_split(paths):
    """None permits initial import. A published index, even an empty one, is never reimported."""
    if manifest(paths).exists() or manifest(paths).is_symlink():
        raise UnsafeSplit("pending batch requires recovery")
    for path in (paths.index_db, paths.runtime_db, paths.index_rev_file, paths.ssot_rev_file, paths.legacy_db):
        if path.resolve() != path:
            raise UnsafeSplit("linked database or revision")
    ssot = paths.ssot_rev_file.read_text(encoding="ascii").strip() if paths.ssot_rev_file.exists() else "0"
    cold = _inspect(paths.index_db, True)
    hot = _inspect(paths.runtime_db, False)
    if cold is None or (_pristine(cold[1]) and not any(cold[0].values())):
        if ssot != "0" or paths.index_rev_file.exists() or hot and (any(hot[0].values()) or hot[1]):
            raise UnsafeSplit("partial split or pre-existing revisions/runtime")
        return None

    counts, meta = cold
    if not hot or not ssot.isdigit() or ssot != meta.get("ssot_rev"):
        raise UnsafeSplit("missing runtime or SSOT revision mismatch")
    runtime, rt_meta = hot
    rev = int(meta.get("index_rev", "0"))
    if rev <= 0 or meta.get(RECEIPT) != rt_meta.get(RECEIPT):
        raise UnsafeSplit("incomplete or mismatched databases")
    wal = paths.index_db.with_suffix(".sqlite-wal")
    if wal.exists() and wal.stat().st_size:
        raise UnsafeSplit("index WAL needs recovery")
    action = "preserved"
    if not paths.index_rev_file.exists() and rev == 1 and meta.get(RECEIPT) and ssot == "0":
        # Both commits succeeded but initial sentinel publication was interrupted.
        write_index_rev(paths.index_rev_file, rev)
        action = "recovered_sentinel"
    elif read_index_rev(paths.index_rev_file) != rev:
        raise UnsafeSplit("index revision mismatch")
    return dict(action=action, index_rev=rev, chunks=counts["chunks"], chunks_fts=counts["chunks_fts"],
                **{k: runtime[k] for k in ("cursors", "hook_dedup", "recall_logs", "runs")})
