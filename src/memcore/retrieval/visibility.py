"""Validate cache results against the vault after RPC, without opening another DB."""
from __future__ import annotations

import os
import re

from memcore.retrieval.policy import SCOPED_TYPES, resolve_scope

from memcore.storage.batch import manifest
from memcore.storage.chunk_text import render_chunk_display


def safe_anchor(text):
    from memcore.ingest.redact import redact_sensitive_text

    return re.sub(r"\s+", " ", redact_sensitive_text(text)).strip()[:80]


def synchronized(paths, conn):
    if manifest(paths).exists():
        return False
    try:
        value = paths.ssot_rev_file.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        value = "0"
    except (OSError, UnicodeError):
        return False
    row = conn.execute("SELECT value FROM meta WHERE key='ssot_rev'").fetchone()
    return bool(row and value.isdigit() and str(row[0]) == value)


def batched_rows(conn, sql, ids):
    """Keep each IN clause within the portable parameter budget.

    For chunk lookups, SQLite's unary + on the TEXT status column keeps
    the planner from scanning the status/date index once per ID batch.
    """
    ids = tuple(ids)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        yield from conn.execute(sql.format(marks=",".join("?" for _ in batch)), batch)


def current_candidates(paths, conn, candidates, *, legacy=False):
    if not synchronized(paths, conn):
        return []
    ids = {c.get("mem_id") or c.get("chunk_id") for c in candidates}
    if not ids:
        return []
    rows = batched_rows(conn,
        """SELECT mem_id, doc_date, section, title, fact, inference, memory_type, entity_ids
            FROM chunks WHERE +status='active' AND mem_id IN ({marks})""", tuple(ids)
    )
    current = {}
    for mid, day, section, title, fact, inf, kind, entities in rows:
        fields = dict(doc_date=day, section=section, text=render_chunk_display(title, fact, inf))
        if not legacy:
            fields.update(title=title, fact=fact, inference=inf, memory_type=kind,
                          entity_ids=[e.strip() for e in entities.split(",") if e.strip()])
        current[mid] = fields
    kept = []
    for item in candidates:
        mid = item.get("mem_id") or item.get("chunk_id")
        fields = current.get(mid)
        if fields and all(item.get(k) == v for k, v in fields.items()):
            kept.append(item)
    return kept


def in_scope(candidates, policy):
    scope = resolve_scope(policy)
    if not scope:
        return candidates
    return [
        c for c in candidates
        if c["memory_type"].strip().lower() not in SCOPED_TYPES
        or not c["entity_ids"] or not scope.isdisjoint(c["entity_ids"])
    ]


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verified_hook_hits(paths, conn, hits, *, legacy=False):
    """Check only final selections, once per source. Never refill or render new text."""
    if not hits:
        return []
    from memcore.storage.obs_parser import SOURCE_FIELDS, parse_observation_text

    def mid(hit):
        return hit.chunk_id if legacy else hit["mem_id"]

    ids = {mid(h) for h in hits}
    rows = batched_rows(conn, "SELECT " + ", ".join(SOURCE_FIELDS) +
                        " FROM chunks WHERE +status='active' AND mem_id IN ({marks})", ids)
    files = {}
    for row in rows:
        key, rel, day = row[:3]
        if rel == f"observations/{day}.md" and day and not re.search(r"[/\\:\x00]", day):
            files.setdefault(day, {})[key] = tuple(row)

    current = {}
    stamps = {}
    for day, expected in files.items():
        path = paths.observations_dir / (day + ".md")
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                continue
            # Keep lstat-to-lstat and fstat-to-fstat comparisons within the same OS API
            # (Windows Python 3.12+ can diverge on fstat vs lstat st_ctime_ns/st_ino).
            before = _stamp(path.lstat())
            with path.open("rb") as stream:
                fd_before = _stamp(os.fstat(stream.fileno()))
                raw = stream.read()
                fd_after = _stamp(os.fstat(stream.fileno()))
            if (fd_before != fd_after or len(raw) != fd_before[2]
                    or fd_before[2:4] != before[2:4]
                    or (os.name != "nt" and fd_before != before)):
                continue
            chunks = parse_observation_text(
                raw.decode("utf-8"), f"observations/{path.name}", day,
                include_inactive=True, wanted_ids=ids, strict=True)
            stamps[path] = before
        except (OSError, ValueError, RuntimeError):
            continue
        for chunk in chunks:
            key = chunk.mem_id
            if key in ids:
                same = tuple(getattr(chunk, f) for f in SOURCE_FIELDS) == expected.get(key)
                current[key] = chunk if same and key not in current else None

    # Recheck all paths after the last parse. This is not a lock across writers.
    for path, before in stamps.items():
        try:
            if before == _stamp(path.lstat()) and path.resolve(strict=True) == path:
                continue
        except (OSError, RuntimeError):
            pass
        for key in files[path.stem]:
            current.pop(key, None)

    def matches(hit):
        chunk = current.get(mid(hit))
        if chunk is None:
            return False
        if legacy:
            return (hit.doc_date, hit.section, hit.text) == (chunk.doc_date, chunk.section, chunk.text)
        fields = ("doc_date", "section", "text", "title", "fact", "inference", "memory_type")
        return (all(hit.get(k) == getattr(chunk, k) for k in fields)
                and hit.get("entity_ids") == [e.strip() for e in chunk.entity_ids.split(",") if e.strip()]
                and hit.get("chunk_id", chunk.mem_id) == chunk.mem_id
                and all(hit[k] == getattr(chunk, k) for k in SOURCE_FIELDS if k in hit and k != "entity_ids"))

    return [h for h in hits if matches(h)] if synchronized(paths, conn) else []
