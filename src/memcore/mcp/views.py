"""Read-only vault projections. No transport, model-supplied permissions or raw traces."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import re

from memcore.config import VaultPaths
from memcore.retrieval.daemon_admission import has_anchor
from memcore.retrieval.pipeline import retrieve_v4
from memcore.search_uncertainty import assess_search_uncertainty
from memcore.state.profile_edit import profile_section_number
from memcore.state.proposals import parse_proposals
from memcore.state.working_sm import load_working_state
from memcore.storage.obs_parser import ObservationChunk, parse_observation_file

PROPOSAL_FIELDS = ("proposal_id", "index", "content", "evidence", "rationale", "risk")
WORKING_FIELDS = ("item_id", "section", "topic", "status", "entity_ids", "updated_at")
PUBLIC_FIELDS = ("mem_id", "doc_date", "doc_path", "memory_type", "status", "title", "fact")


def _fields(obj, names):
    return {key: getattr(obj, key) for key in names}


def _text(path):
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def profile_core(raw: str) -> str:
    lines = []
    visible = False
    for line in raw.splitlines():
        heading = line.lstrip()
        if re.match(r"^#{1,2}(?:\s|$)", heading):
            sec = profile_section_number(heading)
            if sec is not None and sec >= 8:
                break
            visible = bool(sec is not None and 1 <= sec <= 7)
        if visible:
            lines.append(line)
    return "\n".join(lines).strip()


def profile(paths: VaultPaths, *, include_proposals=True, include_version=False) -> dict:
    data = paths.profile_md.read_bytes() if paths.profile_md.is_file() else b""
    raw = data.decode()
    pending = parse_proposals(raw)
    result = dict(text=profile_core(raw), pending_count=len(pending))
    if include_version:
        result["profile_sha256"] = hashlib.sha256(data).hexdigest()
    if include_proposals:
        result["proposals"] = [_fields(p, PROPOSAL_FIELDS) for p in pending]
    return result


def working(paths: VaultPaths) -> dict:
    state = load_working_state(paths.state_dir / "working.json")
    items = [_fields(item, WORKING_FIELDS) for item in state.items if item.status == "active"]
    return dict(text=_text(paths.working_md), items=items)


def resource(paths: VaultPaths, uri: str) -> str:
    if uri == "memcore://profile":
        return profile_core(_text(paths.profile_md))
    if uri == "memcore://working":
        return _text(paths.working_md)
    raise KeyError(uri)


def _observations(paths: VaultPaths, wanted_ids=None):
    for path in sorted(paths.observations_dir.glob("*.md"), reverse=True):
        if path.resolve() == path:
            yield from parse_observation_file(path, include_inactive=True, wanted_ids=wanted_ids)


def _entities(chunk):
    return [s.strip() for s in chunk.entity_ids.split(",") if s.strip()]


def _public(chunk: ObservationChunk) -> dict:
    row = _fields(chunk, PUBLIC_FIELDS)
    row["entity_ids"] = _entities(chunk)
    return row


def search(paths: VaultPaths, query: str, *, cwd="", top_k=3, include_trace=False,
           explain=False, use_daemon=True, mode="explicit") -> dict:
    limit = min(10, max(1, top_k))
    result = retrieve_v4(query, profile_dir=paths.root, workspace_paths=[cwd] if cwd else [],
                         top_k=limit, use_daemon=use_daemon, retrieval_mode=mode)
    # Index revisions need not change after an external Markdown edit. Reject ambiguous
    # IDs and never take text, status, paths or provenance from stale candidates.
    wanted = {hit["mem_id"] for hit in result["hits"]}
    current = {}
    if wanted:
        for chunk in _observations(paths, wanted):
            mid = chunk.mem_id
            if mid in wanted:
                current[mid] = chunk if mid not in current and chunk.status == "active" else None
    verified = []
    for hit in result["hits"]:
        chunk = current.get(hit["mem_id"])
        if chunk is None:
            continue
        if any(k in hit and hit[k] != getattr(chunk, k) for k in ("title", "fact", "doc_date", "memory_type")):
            continue
        if "entity_ids" in hit and hit["entity_ids"] != _entities(chunk):
            continue
        verified.append((hit, chunk))
    verified = verified[:limit]
    if mode == "explicit" and not has_anchor(hit for hit, _ in verified):
        verified = []
    hits = []
    for hit, chunk in verified:
        row = _public(chunk)
        row.update({k: hit.get(k, 0.0) for k in ("fused", "vec_sim", "bm25_norm")})
        hits.append(row)
    data = {"hits": hits}
    ctx = result.get("policy_ctx")
    query_entities = getattr(ctx, "query_entities", ())
    if mode == "explicit":
        data["uncertain"], data["uncertainty_reason"] = assess_search_uncertainty(
            query, hits, query_tokens=result.get("query_tokens"), query_entities=query_entities,
        )
    if include_trace or explain:
        data["trace"] = {k: result[k] for k in ("mode", "skip_reason", "reranker_used") if k in result}
        for key in ("cwd_unmatched", "daemon_protocol_mismatch"):
            if (result.get("trace") or {}).get(key):
                data["trace"][key] = True
    if explain:
        data["trace"].update(policy_pruned=result.get("policy_pruned", 0), elapsed_ms=result.get("elapsed_ms", 0),
                             query_tokens=result.get("query_tokens", []),
                             query_entities=list(query_entities),
                             cwd_entities=list(getattr(ctx, "cwd_entities", ())))
    return data


def _historical(chunk: ObservationChunk, allow_history: bool):
    if chunk.status == "retracted":
        row = _fields(chunk, ("mem_id", "doc_date", "status", "retracted_at"))
        if allow_history:
            row.update(title=chunk.title, fact=chunk.fact)
        else:
            row["body_redacted"] = True
        return row
    return dict(_public(chunk), superseded_by=chunk.superseded_by, superseded_at=chunk.valid_until)


def timeline(paths: VaultPaths, *, mem_id="", entity="", query="", limit=20,
             allow_retracted_history=False) -> dict:
    """Project before filtering. Chain edges refer to IDs, never unfiltered records."""
    mid, eid, term = mem_id.strip(), entity.strip(), query.strip().casefold()
    if not (mid or eid or term):
        raise ValueError("A timeline filter is required")
    rows = []
    upstream = defaultdict(list)
    downstream = {}
    limit = min(50, max(1, limit))
    for chunk in _observations(paths):
        row = _historical(chunk, allow_retracted_history)
        if successor := row.get("superseded_by"):
            upstream[successor].append(row["mem_id"])
            downstream[row["mem_id"]] = [successor]
        if len(rows) == limit or (mid and row["mem_id"] != mid):
            continue
        if eid and eid not in row.get("entity_ids", []):
            continue
        if term and not any(term in row.get(k, "").casefold() for k in ("title", "fact")):
            continue
        rows.append(row)
    ids = [r["mem_id"] for r in rows]
    return dict(items=rows, upstream={i: upstream[i] for i in ids if i in upstream},
                downstream={i: downstream[i] for i in ids if i in downstream})
