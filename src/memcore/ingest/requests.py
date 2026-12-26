"""Plan bounded Stage 1 calls, bind their evidence locally and merge before verification."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
import re

from memcore.ingest.slicer import (
    SessionSlice,
    _extract_date,
    filter_uncommitted_slices,
    format_slice_text,
    slice_session_turns,
)
from memcore.ingest.span_codec import fragment_slices
from memcore.providers.llm import BudgetMeteredProvider, DailyBudgetExceededError, estimate_prompt_tokens

_ABBREV_SPAN_RE = re.compile(r"^(.+)@L(\d+)(?:-L(\d+))?$")


class InputBlocked(DailyBudgetExceededError):
    def __init__(self, sl, reason, estimate):
        self.detail = dict(source=sl.source_key, line=sl.start_line, end=sl.end_line,
                           reason=reason, estimate=estimate)
        super().__init__(reason)


def receipt(session, turns):
    body = [session.source_key, session.last_line, [(t.line_no, t.ts, t.role, t.text) for t in turns]]
    return sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()


def source_slices(session, turns, day, committed):
    raw = slice_session_turns(session.source_key, turns, default_date=session.default_date or day)
    counts = Counter(t.line_no for t in turns)
    result = []
    skipped = 0
    for sl in raw:
        # Previous collectors could save a line tag for a truncated prefix.
        legacy_unsafe = any(counts[t.line_no] > 1 or len(t.text) > (900 if t.role == "user" else 700)
                            for t in sl.turns)
        if sl.fragments or filter_uncommitted_slices([sl], committed) or legacy_unsafe:
            result.append(sl)
        else:
            skipped += 1
    return result, skipped


def _make_subslice(sl: SessionSlice, ctx: list, grp: list) -> SessionSlice:
    start_l, end_l = grp[0].line_no, grp[-1].line_no
    dates = [d for t in grp if (d := _extract_date(t.ts, sl.start_date))]
    start_d = min(dates) if dates else sl.start_date
    end_d = max(dates) if dates else sl.end_date
    tag = f"{sl.source_key}@L{start_l}-L{end_l}"
    body = format_slice_text(sl.source_key, tag, ctx, grp)
    return SessionSlice(sl.source_key, start_l, end_l, start_d, end_d, tuple(ctx), tuple(grp), body, tag)


def _fragment_to_limit(sl: SessionSlice, limit: int, capacity: int, cost) -> list[SessionSlice]:
    width = max(64, min(4000, capacity // 3))
    while width >= 1:
        try:
            parts = list(fragment_slices(sl, width))
        except ValueError as exc:
            raise InputBlocked(sl, "request_header_limit", limit - capacity) from exc
        if all(cost([p]) <= limit for p in parts):
            return parts
        if width <= 16:
            break
        width = max(16, (width * 2) // 3)
    raise InputBlocked(sl, "request_limit", cost([sl]))


def _split_slice_to_limit(sl: SessionSlice, limit: int, capacity: int, cost) -> list[SessionSlice]:
    if capacity <= 0:
        raise InputBlocked(sl, "request_header_limit", limit - capacity)
    if len(sl.turns) <= 1:
        return _fragment_to_limit(sl, limit, capacity, cost)
    turns = list(sl.turns)
    out: list[SessionSlice] = []
    offset = 0
    while offset < len(turns):
        ctx = list(out[-1].turns[-2:]) if out else []
        grp = []
        est_bytes = 256
        while offset + len(grp) < len(turns):
            nxt = turns[offset + len(grp)]
            turn_b = len(nxt.text.encode("utf-8")) + 48
            if grp and est_bytes + turn_b > capacity:
                break
            grp.append(nxt)
            est_bytes += turn_b
        while ctx and cost([_make_subslice(sl, ctx, grp[:1])]) > limit:
            ctx.pop(0)
        cand = _make_subslice(sl, ctx, grp)
        while len(grp) > 1 and cost([cand]) > limit:
            grp.pop()
            cand = _make_subslice(sl, ctx, grp)
        if cost([cand]) <= limit:
            out.append(cand)
        else:
            out.extend(_fragment_to_limit(cand, limit, capacity, cost))
        offset += len(grp)
    return out


def plan(slices, working, entities, limit):
    from memcore.ingest.extractor import build_extraction_messages

    cache: dict[tuple[str, ...], int] = {}

    def cost(group):
        key = tuple(s.span_tag for s in group)
        if key not in cache:
            cache[key] = estimate_prompt_tokens(build_extraction_messages(group, working, entities))
        return cache[key]

    capacity = limit - cost([])
    if slices and capacity <= 0:
        raise InputBlocked(slices[0], "request_header_limit", limit - capacity)
    parts = []
    for sl in slices:
        if sl.fragments and all(cost([part]) <= limit for part in sl.fragments):
            parts.extend(sl.fragments)
        elif not sl.fragments and cost([sl]) <= limit:
            parts.append(sl)
        else:
            parts.extend(_split_slice_to_limit(sl, limit, capacity, cost))

    groups = []
    current = []
    sources = set()
    for sl in parts:
        if cost([sl]) > limit:
            raise InputBlocked(sl, "request_limit", cost([sl]))
        if current and (sl.source_key in sources or cost(current + [sl]) > limit):
            groups.append(current)
            current = []
            sources.clear()
        current.append(sl)
        sources.add(sl.source_key)
    if current:
        groups.append(current)
    return groups, sum(cost(group) for group in groups)


def _match_ref_slice(ref: str, by_span: dict[str, SessionSlice], by_key: dict[str, SessionSlice]) -> SessionSlice | None:
    if not ref:
        return None
    if ref in by_span:
        return by_span[ref]
    if ref in by_key:
        return by_key[ref]
    m = _ABBREV_SPAN_RE.match(ref)
    if not m:
        return None
    sl = by_key.get(m.group(1))
    if sl is None:
        return None
    lo, hi = int(m.group(2)), int(m.group(3) or m.group(2))
    return sl if sl.start_line <= lo <= hi <= sl.end_line else None


def _bind_ref(src_id: str, span_tag: str, by_span: dict[str, SessionSlice], by_key: dict[str, SessionSlice]) -> tuple[str, str]:
    sl = _match_ref_slice(src_id, by_span, by_key)
    if sl is None:
        return src_id, "invalid-request-reference"
    if span_tag:
        sl_span = _match_ref_slice(span_tag, by_span, by_key)
        if sl_span is None or sl_span.span_tag != sl.span_tag:
            return src_id, "invalid-request-reference"
    return sl.source_key, sl.span_tag


def extract_all(provider, slices, working, entities, limit=24000):
    from memcore.ingest.extractor import ExtractionResult, extract_request

    groups, estimate = plan(slices, working, entities, limit)
    if isinstance(provider, BudgetMeteredProvider):
        if estimate > provider.daily_limit:
            raise InputBlocked(slices[0], "input_exceeds_daily_limit", estimate)
        if provider.base_daily_prompt_tokens + estimate > provider.daily_limit:
            raise DailyBudgetExceededError("Defer complete input until the next budget window")

    combined = ExtractionResult([], [], {})
    bound = []
    for group in groups:
        result = extract_request(provider, group, working, entities)
        by_span = {s.span_tag: s for s in group}
        by_key = {s.source_key: s for s in group}
        for cand in result.candidates:
            cand.source_id, cand.span_tag = _bind_ref(cand.source_id, cand.span_tag, by_span, by_key)
        for op in result.working_ops:
            src, tag = _bind_ref(str(op.get("source_id") or ""), str(op.get("span_tag") or ""), by_span, by_key)
            op["source_id"], op["span_tag"] = src, tag
        combined.candidates.extend(result.candidates)
        combined.working_ops.extend(result.working_ops)
        combined.profile_proposals.extend(result.profile_proposals)
        for k, v in result.usage.items():
            combined.usage[k] = combined.usage.get(k, 0) + v
        bound.extend(group)
    return combined, bound
