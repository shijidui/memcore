"""Validate cache results against the vault after RPC, without opening another DB."""
from __future__ import annotations

import re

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


def current_candidates(paths, conn, candidates, *, legacy=False):
    if not synchronized(paths, conn):
        return []
    ids = {c.get("mem_id") or c.get("chunk_id") for c in candidates}
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""SELECT mem_id, doc_date, section, title, fact, inference, memory_type, entity_ids
            FROM chunks WHERE status='active' AND mem_id IN ({marks})""", tuple(ids)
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
    """An explicit project overrides ambient projects; personal queries without explicit project stay cross-project."""
    if policy.query_entities:
        scope = set(policy.query_entities)
    elif policy.has_personal_or_decision:
        scope = set()
    else:
        scope = set(policy.cwd_entities or policy.sliding_entities)
    if not scope:
        return candidates
    return [
        c for c in candidates
        if c["memory_type"] not in ("hard_constraint", "project_decision")
        or not c["entity_ids"] or not scope.isdisjoint(c["entity_ids"])
    ]
