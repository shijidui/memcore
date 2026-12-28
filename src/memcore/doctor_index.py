"""Read-only source diagnostics. Keep index health and Hook eligibility separate."""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from operator import attrgetter
from pathlib import Path

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.doctor_vault import check_legacy_sqlite_index, classify_sqlite_index_health
from memcore.storage.crash_protocol import read_ssot_rev
from memcore.storage.index_db import get_index_meta, read_index_rev
from memcore.storage.obs_parser import SOURCE_FIELDS, unique_observations

GUIDANCE = (
    'Automatic Hook hits may be withheld. Back up first. Sync deletes cache-only rows. '
    'Only after confirming complete readable unlinked Markdown, verified provenance, valid status, unique IDs, '
    'no orphan rows, pending recovery or revision drift, set V to this vault and run '
    'memcore sync --vault "$V" --no-daemon then memcore doctor --vault "$V" --no-daemon.'
)


def _digest(fields):
    # Avoid retaining full observation bodies or reading vectors.
    return hashlib.sha256(repr(fields).encode()).digest()


def check_hook_sources(paths):
    source = {}
    fields = attrgetter(*SOURCE_FIELDS)
    invalid = 0
    for chunk in unique_observations(paths, strict=True):
        invalid += chunk.status == "invalid"
        source[chunk.mem_id] = (_digest(fields(chunk)), chunk.status == "active", chunk.source_span)
    if not paths.index_db.is_file():
        return "WARN", "No split index for automatic source verification. Check sqlite-index."

    changed = orphan = spans = 0
    span_col = SOURCE_FIELDS.index("source_span")
    status_col = SOURCE_FIELDS.index("status")
    with closing(connect_sqlite_ro(paths.index_db)) as conn:
        for row in conn.execute("SELECT " + ",".join(SOURCE_FIELDS) + " FROM chunks"):
            expected = source.pop(row[0], None)
            if expected is None:
                orphan += 1
            elif expected[1] or row[status_col] == "active":
                spans += expected[2] != row[span_col]
                changed += expected[0] != _digest(row)
    missing = sum(active for _, active, _ in source.values())
    counts = f"mismatch={changed} source_span={spans} cache_only={orphan} missing_active={missing} invalid={invalid}"
    if changed or orphan or missing or invalid:
        return "WARN", f"{counts}. {GUIDANCE}"
    return "PASS", counts


def check_sqlite_index(paths: VaultPaths, *, use_daemon: bool = True) -> tuple[str, str]:
    return index_checks(paths, use_daemon)[0][1:]


def _index_health(paths, use_daemon):
    if paths.index_db.is_file():
        conn = connect_sqlite_ro(paths.index_db, timeout=1.0, busy_ms=500)
        try:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            active = conn.execute("SELECT count(*) FROM chunks WHERE status = 'active'").fetchone()[0]
            inactive = conn.execute("SELECT count(*) FROM chunks WHERE status != 'active'").fetchone()[0]
            unembedded = conn.execute(
                "SELECT count(*) FROM chunks WHERE status = 'active' AND "
                "(vec IS NULL OR typeof(vec) != 'blob' OR typeof(dim) != 'integer' OR dim <= 0 OR length(vec) != dim*4)"
            ).fetchone()[0]
            corrupt_vec = conn.execute(
                "SELECT count(*) FROM chunks WHERE status = 'active' AND vec IS NOT NULL AND "
                "(typeof(vec) != 'blob' OR typeof(dim) != 'integer' OR dim <= 0 OR length(vec) != dim*4)"
            ).fetchone()[0]
            fts_cnt = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
            meta_rev = int(get_index_meta(conn, "index_rev", "0") or "0")
            meta_ssot = int(get_index_meta(conn, "ssot_rev", "0") or "0")
        finally:
            conn.close()
        wal_path = Path(str(paths.index_db) + "-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
        return classify_sqlite_index_health(
            paths, ver=ver, active=active, inactive=inactive, unembedded=unembedded, corrupt_vec=corrupt_vec,
            fts_cnt=fts_cnt, file_rev=read_index_rev(paths.index_rev_file), meta_rev=meta_rev,
            file_ssot=read_ssot_rev(paths), meta_ssot=meta_ssot, wal_bytes=wal_bytes, use_daemon=use_daemon,
        )

    if paths.legacy_db.is_file():
        return check_legacy_sqlite_index(paths, use_daemon=use_daemon)

    return "FAIL", f"missing both {paths.index_db} and {paths.legacy_db}"


def index_checks(paths, use_daemon):
    try:
        index = _index_health(paths, use_daemon)
    except (sqlite3.Error, OSError, ValueError):
        index = ("FAIL", "Index or revision unreadable. Preserve all files for recovery.")
    try:
        sources = check_hook_sources(paths)
    except (sqlite3.Error, OSError, UnicodeError, RuntimeError):
        sources = ("WARN", "Cannot verify sources. Check links, encoding and index schema. " + GUIDANCE)
    except ValueError as exc:
        # Retain the existing duplicate-ID failure, with file names but no content or IDs.
        index = ("FAIL", str(exc) if str(exc).startswith("Duplicate mem_id") else "Invalid observations")
        sources = ("WARN", "Cannot verify observations. " + GUIDANCE)
    return [("sqlite-index", *index), ("hook-sources", *sources)]
