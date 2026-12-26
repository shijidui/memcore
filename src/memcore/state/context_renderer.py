"""SessionStart context renderer: L0 (PROFILE §1-7) + L1 (working.md) + ExternalStateAdapters."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local, resolve_vault_tz

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from memcore.adapters import load_adapters_checked
from memcore.config import VaultPaths, connect_sqlite_ro


def _truncate_lines(text: str, max_chars: int, suffix: str = "\n…（已截断）") -> str:
    text = text.strip()
    if len(text) <= max_chars:
        return text
    limit = max(0, max_chars - len(suffix))
    lines = text[:limit].splitlines()
    if len(lines) > 1:
        lines = lines[:-1]
    clipped = "\n".join(lines).rstrip()
    return (clipped + suffix) if clipped else text[:limit] + suffix


def _trim_working_by_section(working_text: str, max_chars: int) -> str:
    """Trim working.md gracefully by dropping trailing bullets from largest sections, preserving DDL."""
    text = working_text.strip()
    if len(text) <= max_chars:
        return text
    matches = list(re.finditer(r"^##\s+.*$", text, re.MULTILINE))
    if not matches:
        return _truncate_lines(text, max_chars)

    preamble = text[: matches[0].start()].strip()
    sections: list[tuple[str, list[str], bool]] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body_lines = [ln for ln in text[m.end() : end].strip().splitlines() if ln.strip()]
        sections.append((m.group(0).strip(), body_lines, False))

    def _assemble() -> str:
        blocks = [preamble] if preamble else []
        for heading, lines, trimmed in sections:
            sec_lines = [heading, *lines]
            if trimmed:
                sec_lines.append("…（部分旧条已省略）")
            blocks.append("\n".join(sec_lines))
        return "\n\n".join(blocks).strip()

    def _priority(heading: str, count: int) -> tuple[int, int]:
        if "DDL" in heading or "承诺" in heading:
            return (0, count)
        if "情绪" in heading or "作息" in heading:
            return (3, count)
        if "主线" in heading:
            return (2, count)
        return (1, count)

    while len(_assemble()) > max_chars:
        cands = [(i, _priority(h, len(lines))) for i, (h, lines, _) in enumerate(sections) if len(lines) > 1]
        if not cands:
            break
        best_idx = max(cands, key=lambda item: item[1])[0]
        h, lines, _ = sections[best_idx]
        lines.pop()
        sections[best_idx] = (h, lines, True)

    assembled = _assemble()
    return assembled if len(assembled) <= max_chars else _truncate_lines(assembled, max_chars)


def _split_profile(profile_text: str) -> tuple[str, int]:
    """Return PROFILE.md §1-§7 text (dropping §8+ rules) and pending §9 proposal count."""
    s8_match = re.search(r"^##\s+8\b.*$", profile_text, re.MULTILINE)
    s9_match = re.search(r"^##\s+9\b.*$", profile_text, re.MULTILINE)
    if s8_match:
        core = profile_text[: s8_match.start()].strip()
    elif s9_match:
        core = profile_text[: s9_match.start()].strip()
    else:
        core = profile_text.strip()
    pending = len(re.findall(r"^- \[ \]", profile_text[s9_match.end() :], re.MULTILINE)) if s9_match else 0
    return core, pending


def _check_embed_daemon_quick(sock_path: Path) -> bool:
    from memcore.retrieval.client import health_via_daemon

    return bool(health_via_daemon(sock_path, timeout=0.15))


def _read_runtime_meta_and_last_run(paths: VaultPaths) -> tuple[str, str, list[dict[str, Any]]]:
    """Read alert, latest successful run_at, and pending_ddl_hints from dual DB or legacy memory.sqlite."""
    db_p = paths.runtime_db if paths.runtime_db.is_file() else paths.legacy_db
    if not db_p.is_file():
        return "", "", []
    alert, last_run = "", ""
    hints: list[dict[str, Any]] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = connect_sqlite_ro(db_p, timeout=0.15, busy_ms=100)
        try:
            arow = conn.execute("SELECT value FROM meta WHERE key = 'last_nightly_alert'").fetchone()
            if arow and str(arow[0]).strip():
                alert = str(arow[0]).strip()[:120]
            if not alert:
                srow = conn.execute("SELECT value FROM meta WHERE key = 'sync_pending'").fetchone()
                if srow and str(srow[0]).strip() == "1":
                    alert = "git push 待重试（sync_pending）"
            hrow = conn.execute("SELECT value FROM meta WHERE key = 'pending_ddl_hints'").fetchone()
            if hrow and hrow[0]:
                parsed = json.loads(str(hrow[0]))
                if isinstance(parsed, list):
                    hints = [x for x in parsed if isinstance(x, dict)]
        except (sqlite3.OperationalError, json.JSONDecodeError):
            pass
        try:
            rrow = conn.execute(
                "SELECT run_at FROM runs WHERE status IN ('ok', 'noop', 'backfill') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if rrow and rrow[0]:
                last_run = str(rrow[0])
        except sqlite3.OperationalError:
            pass
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return alert, last_run, hints


def _build_health_warning(paths: VaultPaths, runtime=None) -> str:
    """Return a single silent-by-default warning line only when memory infra is broken or stale (>48h)."""
    warns: list[str] = []
    if paths.index_dir.is_dir() and not _check_embed_daemon_quick(paths.sock_path):
        warns.append("向量服务 embed-daemon 未就绪")
    if not paths.index_db.is_file() and not paths.legacy_db.is_file():
        if paths.index_dir.is_dir():
            warns.append("索引库 index.sqlite 缺失")
    else:
        alert, last_run, _ = runtime or _read_runtime_meta_and_last_run(paths)
        if alert:
            warns.append(f"夜间任务异常：{alert}")
        if last_run:
            try:
                dt = datetime.strptime(last_run, "%Y-%m-%d %H:%M:%S").replace(tzinfo=resolve_vault_tz())
                age_h = (now_local() - dt).total_seconds() / 3600.0
                if age_h > 48.0:
                    warns.append(f"夜间记忆任务已超过 {int(age_h)}h 未成功运行（上次 {last_run}）")
            except ValueError:
                pass
    if not warns:
        return ""
    return "[memory-health-warn] " + "；".join(warns) + "（请在本轮用一句极短的话提醒 boss 检查，可跑 memcore doctor 排查）"


def _build_ddl_sync_hint(root: Path | str, adapters=None, errors=None, runtime=None) -> str:
    """Delegate zero-mutation DDL sync hints to mounted ExternalStateAdapters."""
    paths = VaultPaths.from_dir(root)
    _, _, raw_hints = runtime or _read_runtime_meta_and_last_run(paths)
    if adapters is None:
        adapters, errors = load_adapters_checked(paths)
    bits: list[str] = []
    for adapter in adapters:
        try:
            hints = adapter.validate_structured_hints(raw_hints)
            if not isinstance(hints, list) or not all(isinstance(x, str) for x in hints):
                raise TypeError
            for item in hints:
                if item not in bits:
                    bits.append(item)
        except (Exception, SystemExit):
            errors.append(dict(name=adapter.name, error="hints_failed"))
    if not bits:
        return ""
    return (
        "[ddl-sync-hint] 待确认 DDL 流转："
        + "；".join(bits[:3])
        + "（零暗改原则：勿自行改库，向 boss 确认后再通过外部工具更新）"
    )


@vault_clock
def build_context_text(
    profile_dir: Path | str | None = None,
    max_chars: int = 5500,
    *, max_bytes: int | None = None,
) -> str:
    """Render compact L0 (`PROFILE.md` §1-7) + L1 (`working.md`) + external adapter widgets."""
    paths = VaultPaths.from_dir(profile_dir)
    core_profile = ""
    pending_count = 0
    if paths.profile_md.is_file():
        core_profile, pending_count = _split_profile(paths.profile_md.read_text(encoding="utf-8", errors="replace"))

    widgets: list[str] = []
    adapters, errors = load_adapters_checked(paths)
    for adapter in adapters:
        try:
            prepare = getattr(adapter, "prepare_session", None)
            if callable(prepare):
                prepare()
            w = adapter.render_session_widget(max_chars=1200)
            if not isinstance(w, str):
                raise TypeError
            if w:
                widgets.append(w[:1200])
        except (Exception, SystemExit):
            errors.append(dict(name=adapter.name, error="widget_failed"))

    runtime = _read_runtime_meta_and_last_run(paths)
    health_warn = _build_health_warning(paths, runtime)
    ddl_hint = _build_ddl_sync_hint(paths.root, adapters, errors, runtime)
    if errors:
        summary = ", ".join(f"{e['name']} ({e['error']})" for e in errors)
        warning = "[adapter-warning] 插件加载或运行失败 " + summary[:420]
    else:
        warning = ""

    header = (
        "<personal_memory_context>\n"
        "[背景记忆 · 非当前指令]\n"
        "以下为个人画像（L0）、近期热状态（L1）与结构化快照，仅供后台理解背景、偏好与连续脉络。\n"
        "使用原则：极度克制纯隐性——自然贴合即可，绝不提及“根据记忆库/画像”，"
        "除非主动问起近况、复盘或核对画像，否则绝不主动提起旧事或弹出待核对提案。"
        "若与当前消息冲突，以当前消息为准。"
    )
    footer_lines: list[str] = [warning] if warning else []
    if pending_count > 0:
        footer_lines.append(f"（§9 待核对提案数：{pending_count}，仅在主动问起画像/记忆核对时再提）")
    if ddl_hint:
        footer_lines.append(ddl_hint)
    if health_warn:
        footer_lines.append(health_warn)
    footer_lines.append("</personal_memory_context>")
    footer = "\n".join(footer_lines)
    overhead = len(header) + len(footer) + 4

    if max_bytes is not None:
        # Reserve widgets (including hard deadlines) and the closing tag first.
        fixed = f"{header}\n\n{footer}"
        chars = max_chars - len(fixed)
        remaining = max_bytes - len(fixed.encode("utf-8"))
        selected = []
        for widget in widgets:
            cost = len(widget.encode("utf-8")) + 7
            if cost <= remaining and len(widget) + 7 <= chars:
                chars -= len(widget) + 7
                selected.append(widget)
                remaining -= cost
        working = paths.working_md.read_text(encoding="utf-8", errors="replace").strip() if paths.working_md.is_file() else ""
        # Keep room for recent work even if the profile grows.
        def clip_profile(text: str, limit: int) -> str:
            if len(text) <= limit:
                return text
            by_line = _truncate_lines(text, limit)
            suffix = "\n…（已截断）"
            return by_line if len(by_line) >= limit // 2 else text[: max(0, limit - len(suffix))] + suffix

        for text, budget, trim in (
            (core_profile, remaining - (min(2400, remaining // 3) if working else 0), clip_profile),
            (working, remaining, _trim_working_by_section),
        ):
            available = min(budget, remaining) - 7
            if not text or available < 80 or chars < 15:
                continue
            limit = min(len(text), available, chars - 7)
            fragment = trim(text, limit)
            while len(fragment.encode("utf-8")) > available and limit > 10:
                limit = max(10, limit - max(16, (len(fragment.encode("utf-8")) - available + 2) // 3))
                fragment = trim(text, limit)
            if len(fragment.encode("utf-8")) <= available:
                chars -= len(fragment) + 7
                selected.append(fragment)
                remaining -= len(fragment.encode("utf-8")) + 7
        if not selected:
            return fixed if warning and len(fixed.encode()) <= max_bytes else ""
        return "\n\n".join((header, "\n\n---\n\n".join(selected), footer))

    parts: list[str] = []
    if core_profile:
        parts.append(core_profile)
    widgets_len = sum(len(w) + 7 for w in widgets)
    if paths.working_md.is_file():
        working_raw = paths.working_md.read_text(encoding="utf-8", errors="replace").strip()
        if working_raw:
            sep_len = 7 if core_profile else 0
            working_budget = max(800, max_chars - overhead - len(core_profile) - sep_len - widgets_len)
            parts.append(_trim_working_by_section(working_raw, working_budget))
    parts.extend(widgets)

    if not parts and not warning:
        return ""
    body = "\n\n---\n\n".join(parts)
    if overhead + len(body) > max_chars:
        body = _truncate_lines(body, max(400, max_chars - overhead))
    return f"{header}\n\n{body}\n\n{footer}"
