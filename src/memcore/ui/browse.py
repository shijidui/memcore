"""Cursor-paginated memory browsing with status, type, entity, and ISO date filters."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
import re
from typing import Any

from memcore.config import VaultPaths
from memcore.mcp import views

_CURSOR_RE = re.compile(r"^([^|\s]+)\|([^\s|]+)$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_iso_date(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if not _ISO_DATE_RE.fullmatch(val):
        raise ValueError("Invalid date filter")
    try:
        date.fromisoformat(val)
    except ValueError as exc:
        raise ValueError("Invalid date filter") from exc
    return val


def browse_memories(
    paths: VaultPaths,
    *,
    status: str = "active",
    memory_type: str = "",
    entity: str = "",
    query: str = "",
    date_from: str = "",
    date_to: str = "",
    limit: int = 30,
    cursor: str = "",
    allow_retracted_history: bool = False,
) -> dict[str, Any]:
    """Cursor-paginated browse view. Redacts retracted bodies BEFORE any filtering or facet counting."""
    st_filter = status.strip().lower() or "active"
    if st_filter not in ("active", "superseded", "retracted", "all"):
        raise ValueError("Invalid status filter")
    type_filter = memory_type.strip().lower()
    ent_filter = entity.strip()
    term = query.strip().casefold()
    d_from = _parse_iso_date(date_from)
    d_to = _parse_iso_date(date_to)
    if d_from and d_to and d_from > d_to:
        raise ValueError("date_from must not exceed date_to")
    page_limit = min(100, max(1, int(limit)))

    cursor_key: tuple[str, str] | None = None
    if cursor.strip():
        m = _CURSOR_RE.fullmatch(cursor.strip())
        if not m:
            raise ValueError("Invalid browse cursor")
        cursor_key = (m.group(1), m.group(2))

    projected: list[dict[str, Any]] = []
    upstream: dict[str, list[str]] = defaultdict(list)
    downstream: dict[str, list[str]] = {}
    status_counts: Counter[str] = Counter()

    if paths.observations_dir.is_dir():
        for chunk in views._observations(paths):
            row = views._historical(chunk, allow_retracted_history)
            status_counts[row["status"]] += 1
            if successor := row.get("superseded_by"):
                upstream[successor].append(row["mem_id"])
                downstream[row["mem_id"]] = [successor]
            projected.append(row)

    # Stable descending order by (doc_date, mem_id) prevents drift under concurrent writes.
    projected.sort(key=lambda r: (str(r.get("doc_date", "")), str(r.get("mem_id", ""))), reverse=True)

    type_counts: Counter[str] = Counter()
    entity_counts: Counter[str] = Counter()
    min_date = ""
    max_date = ""
    filtered: list[dict[str, Any]] = []

    for row in projected:
        if st_filter != "all" and row["status"] != st_filter:
            continue
        doc_date = str(row.get("doc_date", "") or "")
        if _ISO_DATE_RE.fullmatch(doc_date):
            if not min_date or doc_date < min_date:
                min_date = doc_date
            if not max_date or doc_date > max_date:
                max_date = doc_date
        if not row.get("body_redacted"):
            if mtype := row.get("memory_type"):
                type_counts[mtype] += 1
            for eid in row.get("entity_ids") or ():
                entity_counts[eid] += 1
        if type_filter and row.get("memory_type", "").lower() != type_filter:
            continue
        if ent_filter and ent_filter not in (row.get("entity_ids") or ()):
            continue
        if d_from and (not doc_date or doc_date < d_from):
            continue
        if d_to and (not doc_date or doc_date > d_to):
            continue
        if term and not any(term in str(row.get(k, "")).casefold() for k in ("title", "fact")):
            continue
        filtered.append(row)

    total_filtered = len(filtered)
    if cursor_key is not None:
        after_cursor = [r for r in filtered if (str(r.get("doc_date", "")), str(r.get("mem_id", ""))) < cursor_key]
    else:
        after_cursor = filtered

    page = after_cursor[:page_limit]
    has_more = len(after_cursor) > page_limit
    next_cursor = f"{page[-1]['doc_date']}|{page[-1]['mem_id']}" if has_more and page else ""
    ids = [r["mem_id"] for r in page]
    return {
        "items": page,
        "total_filtered": total_filtered,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "date_bounds": {"min": min_date, "max": max_date},
        "facets": {
            "status": {k: int(status_counts.get(k, 0)) for k in ("active", "superseded", "retracted")},
            "types": dict(sorted(type_counts.items())),
            "entities": [{"entity_id": k, "count": v} for k, v in entity_counts.most_common(40)],
        },
        "upstream": {i: upstream[i] for i in ids if i in upstream},
        "downstream": {i: downstream[i] for i in ids if i in downstream},
    }


def check_memory_freshness(
    paths: VaultPaths,
    mem_ids: list[str],
    *,
    allow_retracted_history: bool = False,
) -> dict[str, Any]:
    """Single-pass freshness check for a small batch of memory IDs (redacts retracted bodies)."""
    wanted = [mid.strip() for mid in mem_ids if isinstance(mid, str) and mid.strip()]
    if not wanted or len(wanted) > 50:
        raise ValueError("mem_ids must contain between 1 and 50 non-empty IDs")
    wanted_set = set(wanted)
    found: dict[str, dict[str, Any] | None] = {mid: None for mid in wanted}
    if paths.observations_dir.is_dir():
        for chunk in views._observations(paths, wanted_ids=wanted_set):
            mid = chunk.mem_id
            if mid in wanted_set and found[mid] is None:
                found[mid] = views._historical(chunk, allow_retracted_history)
    return {"items": found}
