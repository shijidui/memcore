"""Read-only Antigravity and Claude Code session log collectors (dynamic home paths)."""

from __future__ import annotations

import glob
import json
from pathlib import Path
from typing import Any

from memcore.collectors.models import (
    CLAUDE_NOISE_RE,
    META_BLOCK_RE,
    USER_REQ_RE,
    SessionBatch,
    decode_dsh_project,
    filter_and_format_turns,
    message_time,
)


def default_agy_glob() -> str:
    return str(Path.home() / ".gemini" / "antigravity" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")


def default_claude_glob() -> str:
    return str(Path.home() / ".claude" / "projects" / "*" / "*.jsonl")


def extract_agy_user_text(raw_content: Any) -> str:
    if not isinstance(raw_content, str):
        return ""
    m = USER_REQ_RE.search(raw_content)
    return m.group(1).strip() if m else META_BLOCK_RE.sub("", raw_content).strip()


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        return "\n".join(t for t in parts if t.strip()).strip()
    return ""


def scan_antigravity(
    since_ts: float,
    cursors: dict[str, tuple[float, int, int]],
    verbose: bool = False,
    agy_glob: str | None = None,
    start_after_ts: float | None = None,
) -> list[SessionBatch]:
    batches: list[SessionBatch] = []
    pattern = agy_glob or default_agy_glob()
    for path_str in sorted(glob.glob(pattern)):
        path = Path(path_str)
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < max(since_ts, start_after_ts or 0.0):
            continue
        session_id = path.parent.parent.parent.name
        source_key = f"agy:{session_id}"
        prev = cursors.get(source_key)
        if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
            continue
        start_line = prev[2] if prev else 0
        if prev and st.st_size < prev[1]:
            if verbose:
                print(f"[agy] file shrank, skipping {source_key}")
            continue

        try:
            raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        if start_line > len(raw_lines):
            continue

        raw_turns: list[tuple[str, str, str]] = []
        raw_timestamps: list[float | None] = []
        raw_cursors: list[tuple[float, int]] = []
        consumed = start_line
        for idx in range(len(raw_lines)):
            try:
                rec = json.loads(raw_lines[idx])
            except ValueError:
                if idx == len(raw_lines) - 1:
                    break
                consumed = idx + 1
                continue
            consumed = idx + 1
            rec_type, rec_src = rec.get("type"), rec.get("source")
            ts_str, epoch = message_time(rec.get("created_at"))
            if rec_type == "USER_INPUT" and rec_src == "USER_EXPLICIT":
                txt = extract_agy_user_text(rec.get("content"))
                if txt:
                    raw_turns.append((ts_str, "user", txt))
                    raw_cursors.append((0.0, consumed))
                    raw_timestamps.append(epoch)
            elif rec_type == "PLANNER_RESPONSE" and rec_src == "MODEL":
                txt = rec.get("content")
                if isinstance(txt, str) and txt.strip():
                    raw_turns.append((ts_str, "assistant", txt.strip()))
                    raw_cursors.append((0.0, consumed))
                    raw_timestamps.append(epoch)

        if consumed <= start_line:
            continue
        cleaned, formatted, substantive, cleaned_cursors = filter_and_format_turns(
            raw_turns, "antigravity", session_id[:8], raw_cursors=raw_cursors, after_line=start_line,
            raw_timestamps=raw_timestamps, after_ts=start_after_ts,
        )
        batches.append(
            SessionBatch(
                source_key=source_key, source_type="antigravity", path=path_str, project=session_id[:8],
                mtime=st.st_mtime, size=st.st_size, last_line=consumed, turns=cleaned,
                formatted_text=formatted, substantive=substantive, turn_cursors=cleaned_cursors,
            )
        )
    return batches


def scan_claude(
    since_ts: float,
    cursors: dict[str, tuple[float, int, int]],
    verbose: bool = False,
    claude_glob: str | None = None,
    start_after_ts: float | None = None,
) -> list[SessionBatch]:
    batches: list[SessionBatch] = []
    pattern = claude_glob or default_claude_glob()
    for path_str in sorted(glob.glob(pattern)):
        path = Path(path_str)
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < max(since_ts, start_after_ts or 0.0):
            continue
        pdir_name = path.parent.name
        source_key = f"claude:{pdir_name}/{path.stem}"
        prev = cursors.get(source_key)
        if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
            continue
        start_line = prev[2] if prev else 0
        if prev and st.st_size < prev[1]:
            if verbose:
                print(f"[claude] file shrank, skipping {source_key}")
            continue

        try:
            raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        if start_line > len(raw_lines):
            continue

        raw_turns: list[tuple[str, str, str]] = []
        raw_timestamps: list[float | None] = []
        raw_cursors: list[tuple[float, int]] = []
        consumed = start_line
        project = ""
        for idx in range(len(raw_lines)):
            try:
                rec = json.loads(raw_lines[idx])
            except ValueError:
                if idx == len(raw_lines) - 1:
                    break
                consumed = idx + 1
                continue
            consumed = idx + 1
            ts_str, epoch = message_time(rec.get("timestamp"))
            if not project and (start_after_ts is None or (epoch is not None and epoch >= start_after_ts)):
                cwd = rec.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    project = Path(cwd.strip()).name
            if rec.get("isSidechain") or rec.get("isMeta"):
                continue
            rec_type = rec.get("type")
            if rec_type not in ("user", "assistant"):
                continue
            msg = rec.get("message") or {}
            txt = CLAUDE_NOISE_RE.sub("", _extract_claude_text(msg.get("content"))).strip()
            if not txt:
                continue
            raw_turns.append((ts_str, rec_type, txt))
            raw_cursors.append((0.0, consumed))
            raw_timestamps.append(epoch)

        if consumed <= start_line:
            continue
        if not project:
            project = decode_dsh_project(pdir_name)
        cleaned, formatted, substantive, cleaned_cursors = filter_and_format_turns(
            raw_turns, "claude", project, raw_cursors=raw_cursors, after_line=start_line,
            raw_timestamps=raw_timestamps, after_ts=start_after_ts,
        )
        batches.append(
            SessionBatch(
                source_key=source_key, source_type="claude", path=path_str, project=project,
                mtime=st.st_mtime, size=st.st_size, last_line=consumed, turns=cleaned,
                formatted_text=formatted, substantive=substantive, turn_cursors=cleaned_cursors,
            )
        )
    return batches
