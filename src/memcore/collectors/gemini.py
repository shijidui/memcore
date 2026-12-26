"""Read-only Google Gemini Takeout (`MyActivity.json`) collector."""

from __future__ import annotations

from memcore.privacy import privacy_policy
from memcore.timeutil import parse_source_time

import json
import re
from html import unescape
from pathlib import Path
from typing import Any

from memcore.collectors.models import SessionBatch, filter_and_format_turns, has_source_clock

HTML_BR_RE = re.compile(r"(?i)<(?:br\s*/?|/p|/div|/li|/h[1-6]|/tr)>")
HTML_TAG_RE = re.compile(r"<[^>]+>")


def default_gemini_path() -> Path:
    return Path.home() / "Downloads" / "Takeout" / "My Activity" / "Gemini Apps" / "MyActivity.json"


def _strip_gemini_html(html_str: str) -> str:
    if not html_str:
        return ""
    text = HTML_TAG_RE.sub("", HTML_BR_RE.sub("\n", html_str))
    return re.sub(r"\n{3,}", "\n\n", unescape(text)).strip()


def _resolve_gemini_json(path_arg: str) -> Path | None:
    if path_arg:
        p = Path(path_arg).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            for cand in (
                p / "MyActivity.json",
                p / "Gemini Apps" / "MyActivity.json",
                p / "My Activity" / "Gemini Apps" / "MyActivity.json",
                p / "Takeout" / "My Activity" / "Gemini Apps" / "MyActivity.json",
            ):
                if cand.is_file():
                    return cand
        return None
    default_p = default_gemini_path()
    return default_p if default_p.is_file() else None


def scan_gemini_takeout(
    gemini_path: str,
    since_ts: float,
    cursors: dict[str, tuple[float, int, int]],
    verbose: bool = False,
    start_after_ts: float | None = None,
) -> list[SessionBatch]:
    json_path = _resolve_gemini_json(gemini_path)
    if json_path is None:
        if verbose:
            print(f"[gemini] MyActivity.json not found (arg={gemini_path!r})")
        return []
    cutoff = max(since_ts, start_after_ts or 0.0)
    try:
        if json_path.stat().st_mtime < cutoff:
            return []
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if verbose:
            print(f"[gemini] failed to load {json_path}: {exc}")
        return []
    if not isinstance(data, list):
        return []

    canvas_events: list[tuple[float, str, str]] = []
    groups: dict[tuple[str, str], list[tuple[float, str, dict[str, Any]]]] = {}
    for rec in data:
        if not isinstance(rec, dict) or not (iso_str := rec.get("time") or ""):
            continue
        if not isinstance(iso_str, str) or (start_after_ts is not None and not has_source_clock(iso_str)):
            continue
        try:
            dt = parse_source_time(iso_str)
        except (ValueError, OverflowError):
            continue
        epoch_ts, day_str, ts_str = dt.timestamp(), dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M")
        title = rec.get("title") or ""
        if title.startswith("Created Gemini Canvas titled "):
            ct = title[len("Created Gemini Canvas titled ") :].strip()
            if ct and (start_after_ts is None or epoch_ts >= start_after_ts):
                canvas_events.append((epoch_ts, day_str, ct))
            continue
        if not title.startswith("Prompted "):
            continue
        conv_id = "unknown"
        for d in rec.get("details") or []:
            if isinstance(d, dict) and str(d.get("name") or "").startswith("https://gemini.google.com/"):
                conv_id = str(d["name"]).rstrip("/").split("/")[-1] or "unknown"
                break
        groups.setdefault((conv_id, day_str), []).append((epoch_ts, ts_str, rec))

    canvas_by_group: dict[tuple[str, str], list[str]] = {}
    for c_ts, c_day, c_title in canvas_events:
        best_key: tuple[str, str] | None = None
        best_dist = 601.0
        for g_key, g_items in groups.items():
            if g_key[1] != c_day:
                continue
            dist = min(abs(it[0] - c_ts) for it in g_items)
            if dist < best_dist:
                best_dist, best_key = dist, g_key
        if best_key is not None:
            canvas_by_group.setdefault(best_key, []).append(c_title)

    batches: list[SessionBatch] = []
    path_str = str(json_path)
    for (conv_id, day_str), items in sorted(groups.items(), key=lambda kv: kv[1][-1][0]):
        items.sort(key=lambda x: x[0])
        latest_ts = items[-1][0]
        if latest_ts < cutoff:
            continue
        source_key = f"gemini:{conv_id}:{day_str}"
        prev = cursors.get(source_key)
        prev_ts = prev[0] if prev else 0.0
        # Stable sort preserves Takeout order among equal timestamps. Position
        # counts records (including empty/private pairs), not emitted turns.
        offset = prev[2] if prev else 0
        if offset > len(items) or (offset and items[offset - 1][0] != prev_ts):
            raise ValueError("Gemini export no longer matches committed prefix")
        if offset == len(items):
            continue

        notebooks = set()
        raw_turns = []
        raw_cursors = []
        for position, (epoch, ts_str, rec) in enumerate(items, 1):
            user = rec["title"][len("Prompted "):].strip()
            if not user:
                continue
            include_notes = position > offset and (
                start_after_ts is None or (epoch >= start_after_ts and privacy_policy(user).remember)
            )
            for subtitle in (rec.get("subtitles") or []) if include_notes else []:
                name = subtitle.get("name", "") if isinstance(subtitle, dict) else ""
                if " was used in this chat" in name:
                    notebooks.add(name.split(" was used in this chat", 1)[0].strip())
            raw_turns.append((ts_str, "user", user))
            raw_cursors.append((epoch, position))
            parts = [str(s.get("html") or "") for s in rec.get("safeHtmlItem") or [] if isinstance(s, dict)]
            answer = _strip_gemini_html("\n".join(parts))
            if answer:
                raw_turns.append((ts_str, "assistant", answer))
                raw_cursors.append((epoch, position))

        project = f"gemini/NB:{','.join(sorted(notebooks))}" if notebooks else "gemini"
        cleaned, formatted, substantive, cleaned_cursors = filter_and_format_turns(
            raw_turns, "gemini", project, raw_cursors=raw_cursors, after_line=offset,
            raw_timestamps=[epoch for epoch, _ in raw_cursors], after_ts=start_after_ts,
        )
        extra_notes: list[str] = []
        if substantive and formatted:
            if (conv_id, day_str) in canvas_by_group:
                ctitles = list(dict.fromkeys(canvas_by_group[(conv_id, day_str)]))[:6]
                extra_notes.append(f"[本会话 Canvas 产出] {'；'.join(ctitles)}")
            if extra_notes and (first_nl := formatted.find("\n")) != -1:
                formatted = formatted[:first_nl] + "\n" + "\n".join(extra_notes) + formatted[first_nl:]

        batches.append(
            SessionBatch(
                source_key=source_key, source_type="gemini", path=path_str, project=project,
                mtime=latest_ts, size=len(items), last_line=len(items), turns=cleaned,
                formatted_text=formatted, substantive=substantive, turn_cursors=cleaned_cursors,
                extra_notes=extra_notes or None,
            )
        )
    return batches
