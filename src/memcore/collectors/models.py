"""Shared collector data models, sanitization, privacy filtering, and lossless batch packing."""

from __future__ import annotations

from memcore.timeutil import (now_local, resolve_vault_tz, parse_source_time,
                              now_local_str as now_shanghai_str, today_local_str as today_shanghai_str)

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from memcore.ingest.redact import redact_sensitive_text
from memcore.retrieval.tokenizer import (
    INTERNAL_PROMPT_PREFIXES,
    META_BLOCK_RE,
    TRIVIAL_ACKS,
    USER_REQ_RE,
    WORKER_PROMPT_RE,
)

from memcore.privacy import privacy_policy

FENCED_CODE_RE = re.compile(r"```[^\n]*\n([\s\S]*?)```")
CLAUDE_NOISE_RE = re.compile(
    r"<(?:ide_opened_file|ide_selection|command-name|command-message|command-args|local-command-stdout|local-command-caveat|task-notification)(?:\s[^>]*)?>[\s\S]*?</(?:ide_opened_file|ide_selection|command-name|command-message|command-args|local-command-stdout|local-command-caveat|task-notification)>"
)


@dataclass
class SessionBatch:
    source_key: str
    source_type: str  # "antigravity" | "dsh" | "claude" | "codex" | "gemini"
    path: str
    project: str
    mtime: float
    size: int
    last_line: int
    turns: list[tuple[str, str, str]]  # (ts_str, role, sanitized_text)
    formatted_text: str
    substantive: bool
    turn_cursors: list[tuple[float, int]] | None = None
    extra_notes: list[str] | None = None
    cursor_mtime: float | None = None
    cursor_size: int | None = None
    continues: bool = False

    @property
    def skip_reason(self) -> str:
        return "" if self.substantive else skip_reason(self.turns)


def skip_reason(turns):
    users = [text for _, role, text in turns if role == "user"]
    if not users:
        return "private_or_empty" if not turns else "no_user"
    if WORKER_PROMPT_RE.search(users[0]):
        return "worker"
    for text in users:
        words = "".join(c for c in text.casefold() if c.isalnum())
        if words and words not in TRIVIAL_ACKS and not re.fullmatch(
            r"(?:嗯|哦|好的?|收到|谢谢|你好|您好|早安|晚安|再见|hi|hello|hey|ok|thanks)+", words
        ):
            return ""
    return "ack_or_noise"


def has_source_clock(value: str) -> bool:
    # fromisoformat accepts bare dates and arbitrary date/time separators.
    return re.match(r"^\d{4}-?\d{2}-?\d{2}[Tt ]\d{2}", value) is not None


def message_time(value, *, milliseconds=False) -> tuple[str, float | None]:
    """The legacy display fallback must never serve as an authorization timestamp."""
    try:
        if milliseconds and type(value) in (int, float):
            epoch = value / 1000.0
            dt = datetime.fromtimestamp(epoch, tz=resolve_vault_tz())
        elif not milliseconds and isinstance(value, str):
            dt = parse_source_time(value)
            epoch = dt.timestamp() if has_source_clock(value) else None
        else:
            return today_shanghai_str(), None
        return dt.strftime("%Y-%m-%d %H:%M"), epoch
    except (ValueError, OverflowError, OSError):
        return today_shanghai_str(), None


def iso_to_shanghai(iso_str: str) -> str:
    return message_time(iso_str)[0]


def ms_to_shanghai(ms: int) -> str:
    return message_time(ms, milliseconds=True)[0]


def decode_dsh_project(workspace_dir: str) -> str:
    parts = [p for p in workspace_dir.strip("-").split("-") if p]
    return parts[-1] if parts else "dsh"


def redact_secrets(text: str) -> str:
    return redact_sensitive_text(text)


def _shrink_code_block(match: re.Match[str]) -> str:
    return "[已省略代码块]" if match.group(1).count("\n") >= 6 else match.group(0)


def sanitize_text(text: str, max_len: int | None = None) -> str:
    """Keep max_len for caller compatibility. Only the request planner splits text."""
    text = META_BLOCK_RE.sub("", text)
    text = CLAUDE_NOISE_RE.sub("", text)
    text = redact_sensitive_text(text)
    text = FENCED_CODE_RE.sub(_shrink_code_block, text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def _format_turns_block(
    turns: list[tuple[str, str, str]],
    source_type: str,
    project: str,
    part_label: str = "",
    extra_notes: list[str] | None = None,
) -> str:
    if not turns:
        return ""
    suffix = f", {part_label}" if part_label else ""
    lines = [f"=== 会话 [{source_type}] ({project}{suffix}, {turns[0][0]} ~ {turns[-1][0]}) ==="]
    if extra_notes:
        lines.extend(extra_notes)
    for ts_str, role, msg in turns:
        speaker = "boss" if role == "user" else "AI"
        lines.append(f"[{ts_str}] {speaker}: {msg}")
    return "\n".join(lines)


def filter_and_format_turns(
    raw_turns: list[tuple[str, str, str]],
    source_type: str,
    project: str,
    raw_cursors: list[tuple[float, int]] | None = None,
    after_line: int = 0,
    raw_timestamps: list[float | None] | None = None,
    after_ts: float | None = None,
) -> tuple[list[tuple[str, str, str]], str, bool, list[tuple[float, int]]]:
    """Apply privacy opt-out filter, secret/PII redaction, and substantive check."""
    cleaned: list[tuple[str, str, str]] = []
    cleaned_cursors: list[tuple[float, int]] = []
    skip_non_user = after_ts is not None

    for idx, (ts_str, role, raw) in enumerate(raw_turns):
        cur = raw_cursors[idx] if raw_cursors and idx < len(raw_cursors) else (0.0, 0)
        if not raw or not raw.strip():
            continue
        msg_ts = raw_timestamps[idx] if raw_timestamps and idx < len(raw_timestamps) else None
        in_window = after_ts is None or (
            msg_ts is not None and math.isfinite(msg_ts) and msg_ts >= after_ts
        )
        # Replay even the committed prefix. A prior cursor may predate this grant.
        if role == "user":
            skip_non_user = not privacy_policy(raw).remember or not in_window
        if after_line and cur[1] <= after_line:
            continue
        if skip_non_user or not in_window or role not in ("user", "assistant"):
            continue
        s = sanitize_text(raw)
        if s:
            cleaned.append((ts_str, role, s))
            cleaned_cursors.append(cur)

    if skip_reason(cleaned):
        return cleaned, "", False, cleaned_cursors
    return cleaned, _format_turns_block(cleaned, source_type, project), True, cleaned_cursors


def _parse_iso_date(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def compute_batch_date_window(batch: list[SessionBatch]) -> tuple[date, date, str]:
    """Compute allowed `[min_date - 1d, max_date + 1d]` window and anchor date for a session batch."""
    dates: list[date] = []
    for b in batch:
        for ts_str, _, _ in b.turns:
            if len(ts_str) >= 10:
                d = _parse_iso_date(ts_str[:10])
                if d is not None:
                    dates.append(d)
        if b.mtime > 0:
            dates.append(datetime.fromtimestamp(b.mtime, tz=resolve_vault_tz()).date())
    if not dates:
        today_d = now_local().date()
        return today_d - timedelta(days=1), today_d + timedelta(days=1), today_d.isoformat()
    return min(dates) - timedelta(days=1), max(dates) + timedelta(days=1), max(dates).isoformat()


def _split_oversized_batch(b: SessionBatch, max_chars: int) -> list[SessionBatch]:
    from memcore.collectors.chunking import split_batch

    return list(split_batch(b, max_chars))


def _pack_batches(substantive_batches, max_chars, max_batches):
    """Limit whole commit units, never a prefix of one fragmented input."""
    from memcore.collectors.chunking import atomic_batches

    groups = []
    current = []
    keys = set()
    used = 0
    for batch in substantive_batches:
        for unit in atomic_batches(batch, max_chars):
            size = len(unit.formatted_text)
            if current and (unit.source_key in keys or used + size > max_chars):
                groups.append(current)
                current, used = [], 0
                keys.clear()
            current.append(unit)
            used += size
            keys.add(unit.source_key)
    if current:
        groups.append(current)
    limit = max_batches if max_batches > 0 else len(groups)
    return groups[:limit], [b for group in groups[limit:] for b in group]


__all__ = [
    "CLAUDE_NOISE_RE",
    "INTERNAL_PROMPT_PREFIXES",
    "META_BLOCK_RE",
    "SessionBatch",
    "USER_REQ_RE",
    "_format_turns_block",
    "_pack_batches",
    "_parse_iso_date",
    "_split_oversized_batch",
    "compute_batch_date_window",
    "decode_dsh_project",
    "filter_and_format_turns",
    "iso_to_shanghai",
    "ms_to_shanghai",
    "now_shanghai_str",
    "redact_secrets",
    "sanitize_text",
    "today_shanghai_str",
]
