"""Stage 1 unified structured extractor for both `sample` (样本) and `watching` (观察中)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from memcore.ingest.redact import redact_sensitive_text
from memcore.ingest.slicer import SessionSlice
from memcore.providers.llm import LLMProvider, LLMProviderError

VALID_SECTIONS = frozenset({"sample", "watching"})
VALID_MEMORY_TYPES = frozenset(
    {
        "hard_constraint",
        "project_decision",
        "fact",
        "milestone",
        "personal_pattern",
        "emotional_pulse",
    }
)
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


@dataclass(frozen=True)
class EvidenceSpan:
    turn_idx: int
    quote: str


@dataclass
class MemoryCandidate:
    section: str  # "sample" | "watching"
    source_id: str
    span_tag: str
    event_date: str
    memory_type: str
    title: str
    fact: str
    inference: str = ""
    entity_ids: list[str] = field(default_factory=list)
    evidence_spans: list[EvidenceSpan] = field(default_factory=list)
    verified_range: tuple[str, int, int] | None = field(default=None, init=False)


class Stage1FailClosedError(RuntimeError):
    """Raised when Stage 1 extraction fails after retry; carries spent token usage."""

    def __init__(self, message: str, usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.usage = usage or {}


@dataclass
class ExtractionResult:
    candidates: list[MemoryCandidate]
    working_ops: list[dict[str, Any]]
    usage: dict[str, Any]
    profile_proposals: list[dict[str, Any]] = field(default_factory=list)


STAGE1_SYSTEM_PROMPT = """据原文输出JSON，无则空数组：
{"memory_candidates":[{"section":"sample|watching","source_id":"ID","event_date":"YYYY-MM-DD","memory_type":"hard_constraint|project_decision|fact|milestone|personal_pattern|emotional_pulse","title":"…","fact":"…","inference":"","entity_ids":[],"evidence_spans":[{"turn_idx":0,"quote":"…"}]}],"working_ops":[{"op":"upsert","item_id":"旧ID/新增省","section":"mainlines|decisions|commitments|emotional_pulse","topic":"…","summary":"…","source_id":"ID","evidence_spans":[{"turn_idx":0,"quote":"…"}]},{"op":"resolve","item_id":"ID","resolution_note":"…","source_id":"ID","evidence_spans":[{"turn_idx":0,"quote":"…"}]}]}
单来源引1-3段原话；working_ops须引user轮，更新带原item_id，完成/取消才resolve。"""


def compact_working_for_stage1(working_state: Any, max_bytes: int = 4000) -> str:
    """Serialize bounded working state summary for Stage 1 without blowing prompt budget."""
    items = [it for it in getattr(working_state, "items", []) if getattr(it, "status", "active") == "active"]
    if not items:
        return "{}"
    ordered = sorted(items, key=lambda x: (1 if x.pinned else 0, x.updated_at, x.item_id), reverse=True)
    out: list[dict[str, Any]] = []
    for it in ordered:
        # Truncation can discard a header name while retaining its sensitive value.
        summary = redact_sensitive_text(it.summary).strip()
        if len(summary) > 140:
            summary = "…" + summary[-139:].lstrip()
        entry: dict[str, Any] = {"id": it.item_id, "sec": it.section, "topic": it.topic, "summary": summary}
        if it.entity_ids:
            entry["ent"] = it.entity_ids
        if it.pinned:
            entry["pinned"] = True
        cand = json.dumps({"items": [*out, entry]}, ensure_ascii=False, separators=(",", ":"))
        if out and len(cand.encode("utf-8")) > max_bytes:
            break
        out.append(entry)
    return json.dumps({"items": out}, ensure_ascii=False, separators=(",", ":")) if out else "{}"


def extract_json_object(raw_text: str) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    m = JSON_FENCE_RE.search(txt)
    if m:
        txt = m.group(1).strip()
    data = json.loads(txt)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object at root")
    return data


def build_extraction_messages(
    slices: list[SessionSlice],
    working_summary_json: str = "{}",
    entity_ids_hint: list[str] | None = None,
) -> list[dict[str, str]]:
    if any(sl.fragments for sl in slices):
        raise ValueError("Expand fragmented slices with the request planner first")
    blocks = [sl.formatted_text for sl in slices]
    # Do not spend the request budget on empty state or registry scaffolding.
    parts = []
    if entity_ids_hint:
        parts.append("允许实体ID: " + ", ".join(entity_ids_hint))
    if working_summary_json != "{}":
        parts.append("活跃项: " + working_summary_json)
    user_content = "\n".join(parts + blocks)
    return [
        {"role": "system", "content": STAGE1_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def valid_evidence(spans):
    return isinstance(spans, list) and 1 <= len(spans) <= 3 and all(
        isinstance(s, dict) and type(s.get("turn_idx")) is int and s["turn_idx"] >= 0
        and isinstance(s.get("quote"), str) and s["quote"].strip() for s in spans
    )


def validate_payload(data):
    def require(item, *keys):
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in keys):
            raise ValueError("Missing or invalid required text field")

    if "memory_candidates" not in data or (not data["memory_candidates"] and "working_ops" not in data):
        raise ValueError("Missing explicit extraction arrays")
    for key in ("memory_candidates", "working_ops", "profile_proposals"):
        rows = data.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(f"Invalid {key}")
        for r in rows:
            if any(not isinstance(r[k], str) for k in ("inference", "span_tag", "source_id", "item_id", "section") if k in r):
                raise ValueError("Invalid text field")
            ids = r.get("entity_ids", [])
            if not isinstance(ids, list) or not all(isinstance(x, str) and re.fullmatch(r"[\w.-]+", x) for x in ids):
                raise ValueError("Invalid entity IDs")
            if key == "memory_candidates":
                require(r, "source_id", "event_date", "fact", "title", "section", "memory_type")
                if r["section"] not in VALID_SECTIONS or r["memory_type"] not in VALID_MEMORY_TYPES:
                    raise ValueError("Invalid candidate category")
                if not valid_evidence(r.get("evidence_spans")):
                    raise ValueError("Malformed candidate evidence")
            elif key == "profile_proposals":
                require(r, "content", "evidence", "rationale", "risk")
            elif r.get("op") == "resolve":
                require(r, "item_id", "resolution_note")
            elif r.get("op") == "upsert":
                require(r, "topic", "summary", "section")
                if "pinned" in r and type(r["pinned"]) is not bool:
                    raise ValueError("Invalid pinned flag")
            else:
                raise ValueError("Invalid state operation")


def parse_extraction_payload(
    payload: dict[str, Any],
    slices: list[SessionSlice] | dict[str, str],
) -> tuple[list[MemoryCandidate], list[dict[str, Any]], list[dict[str, Any]]]:
    slices_by_span: dict[str, SessionSlice] = {}
    slices_by_source: dict[str, list[SessionSlice]] = {}
    legacy_span_map: dict[str, str] = {}
    if isinstance(slices, dict):
        legacy_span_map = slices
    else:
        for sl in slices:
            slices_by_span[sl.span_tag] = sl
            slices_by_source.setdefault(sl.source_key, []).append(sl)

    raw_cands = payload.get("memory_candidates")
    candidates: list[MemoryCandidate] = []
    if isinstance(raw_cands, list):
        for item in raw_cands:
            if not isinstance(item, dict):
                continue
            sec = str(item.get("section") or "sample").strip().lower()
            if sec not in VALID_SECTIONS:
                sec = "sample"
            mtype = str(item.get("memory_type") or "fact").strip().lower()
            if mtype not in VALID_MEMORY_TYPES:
                mtype = "fact"
            src_id = str(item.get("source_id") or "").strip()
            raw_spans = item.get("evidence_spans")
            spans: list[EvidenceSpan] = []
            if isinstance(raw_spans, list):
                for sp in raw_spans:
                    if isinstance(sp, dict) and str(sp.get("quote") or "").strip():
                        try:
                            tidx = int(sp.get("turn_idx", 0))
                        except (TypeError, ValueError):
                            tidx = 0
                        spans.append(EvidenceSpan(turn_idx=tidx, quote=str(sp["quote"]).strip()))
            eids = [str(e).strip() for e in (item.get("entity_ids") or []) if str(e).strip()]
            raw_span_tag = str(item.get("span_tag") or "").strip()
            if not raw_span_tag:
                if src_id in slices_by_span:
                    raw_span_tag = src_id
                elif src_id in slices_by_source and len(slices_by_source[src_id]) == 1:
                    raw_span_tag = slices_by_source[src_id][0].span_tag
                elif legacy_span_map:
                    raw_span_tag = legacy_span_map.get(src_id, src_id)
            candidates.append(
                MemoryCandidate(
                    section=sec,
                    source_id=src_id,
                    span_tag=raw_span_tag,
                    event_date=str(item.get("event_date") or "").strip(),
                    memory_type=mtype,
                    title=str(item.get("title") or "").strip(),
                    fact=str(item.get("fact") or "").strip(),
                    inference=str(item.get("inference") or "").strip(),
                    entity_ids=eids,
                    evidence_spans=spans,
                )
            )

    raw_ops = payload.get("working_ops")
    working_ops = [op for op in raw_ops if isinstance(op, dict)] if isinstance(raw_ops, list) else []
    raw_props = payload.get("profile_proposals")
    profile_proposals = [p for p in raw_props if isinstance(p, dict)] if isinstance(raw_props, list) else []
    return candidates, working_ops, profile_proposals


def extract_request(
    provider: LLMProvider,
    slices: list[SessionSlice],
    working_summary_json: str = "{}",
    entity_ids_hint: list[str] | None = None,
) -> ExtractionResult:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost_cny": 0.0}
    if not slices:
        return ExtractionResult(candidates=[], working_ops=[], usage=usage, profile_proposals=[])

    messages = build_extraction_messages(slices, working_summary_json, entity_ids_hint)
    payload: dict[str, Any] | None = None
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = provider.complete(messages, temperature=0.0, response_format={"type": "json_object"})
            usage["prompt_tokens"] += resp.prompt_tokens
            usage["completion_tokens"] += resp.completion_tokens
            usage["cache_hit_tokens"] += resp.cache_hit_tokens
            usage["estimated_cost_cny"] = round(usage["estimated_cost_cny"] + resp.estimated_cost_cny, 6)
            payload = extract_json_object(resp.content)
            validate_payload(payload)
            last_err = None
            break
        except (LLMProviderError, ValueError, KeyError) as exc:
            last_err = exc
            if attempt == 0:
                from memcore.providers.reservation import maybe_retry_backoff
                maybe_retry_backoff(provider, exc, attempt)
            continue

    if last_err is not None or payload is None:
        raise Stage1FailClosedError(
            f"Stage 1 failed closed after retry: {last_err}",
            usage=dict(usage),
        ) from last_err

    candidates, working_ops, profile_proposals = parse_extraction_payload(payload, slices)
    return ExtractionResult(
        candidates=candidates,
        working_ops=working_ops,
        usage=usage,
        profile_proposals=profile_proposals,
    )

def run_stage1_extraction(provider, slices, working_summary_json="{}", entity_ids_hint=None):
    """Compatibility entrypoint using the same bounded request planner as ingest."""
    from memcore.ingest.requests import extract_all

    result, _ = extract_all(provider, slices, working_summary_json, entity_ids_hint)
    return result
