"""Lossless 24,000-char session slicer with 2-turn read-only overlap & crash-idempotent span filter."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from memcore.ingest.span_codec import fragment_slices, SUFFIX
from pathlib import Path

SPAN_REF_RE = re.compile(r"\b([a-z0-9_-]+:[^\s,;>]+@L(\d+)-L(\d+))", re.IGNORECASE)
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class Turn:
    line_no: int
    ts: str
    role: str
    text: str


@dataclass(frozen=True)
class SessionSlice:
    source_key: str
    start_line: int
    end_line: int
    start_date: str
    end_date: str
    context_turns: tuple[Turn, ...]
    turns: tuple[Turn, ...]
    formatted_text: str
    span_tag: str
    fragments: tuple[SessionSlice, ...] = ()


def _extract_date(ts: str, fallback: str = "") -> str:
    m = DATE_PREFIX_RE.match((ts or "").strip())
    return m.group(1) if m else fallback


def _format_turn_line(idx: int, t: Turn) -> str:
    return f"[T{idx} | L{t.line_no} | {t.ts} | {t.role}] {t.text}"


def format_slice_text(
    source_key: str,
    span_tag: str,
    context_turns: list[Turn],
    turns: list[Turn],
) -> str:
    lines: list[str] = [f"=== SESSION {source_key} ({span_tag}) ==="]
    if context_turns:
        lines.append("[前段上下文衔接，勿重复提炼]")
        for ci, ct in enumerate(context_turns, 1):
            lines.append(f"[CTX-{ci} | L{ct.line_no} | {ct.ts} | {ct.role}] {ct.text}")
        lines.append("[本片待提炼正文]")
    for idx, t in enumerate(turns):
        lines.append(_format_turn_line(idx, t))
    return "\n".join(lines)


def slice_session_turns(
    source_key: str,
    turns: list[Turn],
    max_chars: int = 24_000,
    overlap_turns: int = 2,
    default_date: str = "",
) -> list[SessionSlice]:
    """Losslessly slice session turns into chunks <= `max_chars` with read-only overlap lead-in.

    Invariants:
      - `[t for s in slices for t in s.turns] == turns` (100% lossless).
      - `start_line..end_line` strictly monotonic across slices.
      - Slice `k > 0` prepends previous slice's last `overlap_turns` as read-only `context_turns`.
    """
    if not turns:
        return []

    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    # Discard overlap before splitting an oversized turn into child requests.
    slices = []
    offset = 0
    while offset < len(turns):
        ctx = list(slices[-1].turns[-overlap_turns:]) if slices and overlap_turns > 0 else []
        first = turns[offset]
        start_line = first.line_no
        grp = []
        body_size = 0
        for pos in range(offset, len(turns)):
            turn = turns[pos]
            tag = f"{source_key}@L{start_line}-L{turn.line_no}"
            extra = 1 + len(_format_turn_line(len(grp), turn))
            if not grp:
                while ctx and len(format_slice_text(source_key, tag, ctx, [])) + extra > max_chars:
                    ctx.pop(0)
            if grp and len(format_slice_text(source_key, tag, ctx, [])) + body_size + extra > max_chars:
                break
            body_size += extra
            grp.append(turn)
        offset += len(grp)
        end_line = grp[-1].line_no
        dates = [d for t in grp if (d := _extract_date(t.ts, default_date))]
        start_d = min(dates) if dates else default_date
        end_d = max(dates) if dates else default_date
        span_tag = f"{source_key}@L{start_line}-L{end_line}"
        formatted = format_slice_text(source_key, span_tag, ctx, grp)

        slices.append(
            SessionSlice(
                source_key=source_key,
                start_line=start_line,
                end_line=end_line,
                start_date=start_d,
                end_date=end_d,
                context_turns=tuple(ctx),
                turns=tuple(grp),
                formatted_text=formatted,
                span_tag=span_tag,
            )
        )
        if len(formatted) > max_chars:
            # The public view retains whole turns. Extraction consumes all children.
            children = tuple(fragment_slices(slices[-1], max_chars))
            slices[-1] = replace(slices[-1], formatted_text=children[0].formatted_text[:max_chars-1] + "…",
                                 fragments=children)
    return slices


def parse_span_tag(span: str) -> tuple[str, int, int] | None:
    m = SPAN_REF_RE.search(span or "")
    if not m:
        return None
    full = m.group(1)
    src_key = full.rsplit("@L", 1)[0]
    return src_key, int(m.group(2)), int(m.group(3))


def collect_committed_spans(observations_dir: Path) -> set[tuple[str, int, int]]:
    """Scan persisted `observations/*.md` for `src=<source_key>@L<start>-L<end>` anchors."""
    committed: set[tuple[str, int, int]] = set()
    if not observations_dir.is_dir():
        return committed
    for md_file in sorted(observations_dir.glob("*.md")):
        txt = md_file.read_text(encoding="utf-8", errors="replace")
        for m in SPAN_REF_RE.finditer(txt):
            if txt.startswith("~v1.", m.end()):
                continue
            full = m.group(1)
            src_key = full.rsplit("@L", 1)[0]
            committed.add((src_key, int(m.group(2)), int(m.group(3))))
    return committed


def is_slice_committed(sl: SessionSlice, committed_spans: set[tuple[str, int, int]]) -> bool:
    """Return True if this slice's line range is already covered by a persisted SSOT span."""
    if sl.fragments or SUFFIX.search(sl.span_tag):
        return False
    for src_key, s_start, s_end in committed_spans:
        if src_key == sl.source_key and s_start <= sl.start_line and s_end >= sl.end_line:
            return True
    return False


def filter_uncommitted_slices(
    slices: list[SessionSlice],
    committed_spans: set[tuple[str, int, int]],
) -> list[SessionSlice]:
    """Skip already-landed line spans on crash recovery rerun (0 duplicate observations)."""
    return [sl for sl in slices if not is_slice_committed(sl, committed_spans)]
