"""Backward-compatible helper functions for `bin/extract_nightly.py` and legacy unit tests."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from memcore.collectors.models import SessionBatch, _parse_iso_date, now_shanghai_str, today_shanghai_str
from memcore.config import atomic_write_text
from memcore.state.proposals import append_section9_proposals, load_rejected_proposal_texts

REQUIRED_WORKING_SECTIONS = (
    "## 近期主线与进展",
    "## 近期在纠结的事 / 待定决策",
    "## 近期承诺与 DDL",
    "## 近期情绪、作息与生活片段",
)


def cursors_snapshot_path(profile_dir: Path) -> Path:
    return profile_dir / "state" / "cursors.json"


def export_cursors_snapshot(conn: sqlite3.Connection, profile_dir: Path) -> bool:
    rows = conn.execute(
        "SELECT source_key, last_mtime, last_size, last_line FROM cursors ORDER BY source_key ASC"
    ).fetchall()
    lines = ['{\n  "schema_version": 1,\n  "cursors": {']
    body = [
        f'    {json.dumps(str(k), ensure_ascii=False)}: [{round(float(m), 6)}, {int(sz)}, {int(ln)}]'
        for k, m, sz, ln in rows
    ]
    if body:
        lines.append(",\n".join(body))
    lines.append("  }\n}\n")
    rendered = "\n".join(lines) if body else '{\n  "schema_version": 1,\n  "cursors": {}\n}\n'
    target = cursors_snapshot_path(profile_dir)
    if target.is_file():
        try:
            if target.read_text(encoding="utf-8") == rendered:
                return False
        except OSError:
            pass
    atomic_write_text(target, rendered, mode=0o600)
    return True


def restore_cursors_from_snapshot_if_empty(conn: sqlite3.Connection, profile_dir: Path) -> int:
    if conn.execute("SELECT count(*) FROM cursors").fetchone()[0] > 0:
        return 0
    snap = cursors_snapshot_path(profile_dir)
    if not snap.is_file():
        return 0
    try:
        data = json.loads(snap.read_text(encoding="utf-8"))
        entries = data.get("cursors") if isinstance(data, dict) else None
        if not isinstance(entries, dict) or not entries:
            return 0
    except (OSError, json.JSONDecodeError):
        return 0

    ts = now_shanghai_str()
    restored = 0
    for skey, info in sorted(entries.items()):
        skey_str = str(skey)
        inferred = skey_str.split(":", 1)[0] if ":" in skey_str else "unknown"
        if isinstance(info, list) and len(info) == 3:
            c_type, c_path, c_mtime, c_size, c_line = inferred, "", float(info[0]), int(info[1]), int(info[2])
        elif isinstance(info, dict):
            c_type = str(info.get("source_type") or inferred)
            c_path = str(info.get("path") or "")
            c_mtime = float(info.get("last_mtime") or 0.0)
            c_size = int(info.get("last_size") or 0)
            c_line = int(info.get("last_line") or 0)
        else:
            continue
        conn.execute(
            """
            INSERT OR IGNORE INTO cursors(source_key, source_type, path, last_mtime, last_size, last_line, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (skey_str, c_type, c_path, c_mtime, c_size, c_line, ts),
        )
        restored += 1
    conn.commit()
    return restored


def init_db(db_path: Path, profile_dir: Path | None = None) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=3.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=3000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cursors (
            source_key TEXT PRIMARY KEY,
            source_type TEXT NOT NULL,
            path TEXT NOT NULL,
            last_mtime REAL NOT NULL,
            last_size INTEGER NOT NULL,
            last_line INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT NOT NULL,
            agy_files INTEGER,
            dsh_files INTEGER,
            claude_files INTEGER DEFAULT 0,
            codex_files INTEGER DEFAULT 0,
            gemini_files INTEGER DEFAULT 0,
            turns_extracted INTEGER,
            status TEXT,
            summary TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    conn.commit()
    restore_cursors_from_snapshot_if_empty(conn, profile_dir or db_path.parent.parent)
    return conn


def load_cursors(conn: sqlite3.Connection) -> dict[str, tuple[float, int, int]]:
    rows = conn.execute("SELECT source_key, last_mtime, last_size, last_line FROM cursors").fetchall()
    return {str(k): (float(m), int(s), int(ln)) for k, m, s, ln in rows}


def save_cursors(conn: sqlite3.Connection, batches: list[SessionBatch], profile_dir: Path) -> None:
    ts = now_shanghai_str()
    for b in batches:
        c_mtime = b.mtime if b.cursor_mtime is None else b.cursor_mtime
        c_size = b.size if b.cursor_size is None else b.cursor_size
        conn.execute(
            """
            INSERT INTO cursors(source_key, source_type, path, last_mtime, last_size, last_line, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                last_mtime=excluded.last_mtime, last_size=excluded.last_size,
                last_line=excluded.last_line, updated_at=excluded.updated_at
            """,
            (b.source_key, b.source_type, b.path, c_mtime, c_size, b.last_line, ts),
        )
    conn.commit()
    export_cursors_snapshot(conn, profile_dir)


def format_short_provenance(source_keys: list[str] | None) -> str:
    if not source_keys:
        return ""
    tags: list[str] = []
    for raw in source_keys:
        s = str(raw or "").strip()
        if not s or ":" not in s:
            continue
        parts = s.split(":")
        stype, rest = parts[0], ":".join(parts[1:])
        if stype in ("agy", "codex"):
            tag = f"{stype}:{rest[:8]}"
        elif stype in ("claude", "dsh"):
            tag = f"{stype}:{rest.split('/')[-1][:8]}"
        elif stype == "gemini" and len(parts) >= 3:
            tag = f"gemini:{parts[1][:10]}:{parts[2][-5:]}"
        else:
            tag = f"{stype}:{rest[:12]}"
        if tag not in tags:
            tags.append(tag)
    if not tags:
        return ""
    return ",".join(tags[:4]) + f",+{len(tags) - 4}" if len(tags) > 4 else ",".join(tags)


def update_observations(
    profile_dir: Path,
    observations: list[dict[str, Any]],
    watching: list[str],
    conn: sqlite3.Connection | None = None,
    allowed_date_range: tuple[date, date] | None = None,
    default_date_override: str = "",
    source_keys: list[str] | None = None,
    verbose: bool = False,
) -> list[str]:
    _ = (conn, verbose)
    changed: list[str] = []
    if not observations and not watching:
        return changed
    default_date = default_date_override or today_shanghai_str()
    src_tag = format_short_provenance(source_keys)
    src_comment = f" <!-- src: {src_tag} -->" if src_tag else ""

    by_date: dict[str, list[dict[str, Any]]] = {}
    for item in observations:
        if not isinstance(item, dict):
            continue
        title, event = str(item.get("title") or "").strip(), str(item.get("event") or "").strip()
        if not title or not event:
            continue
        d = str(item.get("date") or "").strip()
        parsed_d = _parse_iso_date(d) if re.match(r"^\d{4}-\d{2}-\d{2}$", d) else None
        if parsed_d is None or (allowed_date_range is not None and not (allowed_date_range[0] <= parsed_d <= allowed_date_range[1])):
            d = default_date
        by_date.setdefault(d, []).append(item)
    if watching and not by_date:
        by_date[default_date] = []

    obs_dir = profile_dir / "observations"
    obs_dir.mkdir(parents=True, exist_ok=True)
    sorted_dates = sorted(by_date.items())
    clean_watching = [str(w).strip().lstrip("- ").strip() for w in watching if str(w).strip()]

    for idx_date, (date_str, items) in enumerate(sorted_dates):
        target = obs_dir / f"{date_str}.md"
        existing = (
            target.read_text(encoding="utf-8")
            if target.is_file()
            else f"# 观察日志 · {date_str}\n\n## 今日样本\n\n## 观察中（未到门槛）\n"
        )
        watch_hdr = "## 观察中（未到门槛）"
        sample_part, watch_part = existing.split(watch_hdr, 1) if watch_hdr in existing else (existing.rstrip() + "\n\n", "\n")
        next_num = max((int(n) for n in re.findall(r"^(\d+)\.\s", sample_part, re.MULTILINE)), default=0) + 1
        modified = False
        new_lines: list[str] = []
        for item in items:
            title = str(item["title"]).strip().rstrip("。")
            event = str(item["event"]).strip()
            inf = re.sub(r"\s*[|｜]\s*推断\s*$", "", str(item.get("inference") or "")).strip()
            if title in sample_part:
                continue
            new_lines.append(f"{next_num}. **{title}。** {event} → {inf}｜推断{src_comment}" if inf else f"{next_num}. **{title}。** {event}{src_comment}")
            next_num += 1
            modified = True
        if new_lines:
            sample_part = sample_part.rstrip() + "\n" + "\n".join(new_lines) + "\n\n"
        if idx_date == len(sorted_dates) - 1 and clean_watching:
            w_lines = [f"- {w}{src_comment}" for w in clean_watching if w and w not in watch_part]
            if w_lines:
                watch_part = watch_part.rstrip() + "\n" + "\n".join(w_lines) + "\n"
                modified = True
        if modified or not target.is_file():
            final_text = sample_part.rstrip() + "\n\n" + watch_hdr + "\n" + watch_part.lstrip("\n").rstrip() + "\n"
            atomic_write_text(target, final_text, mode=0o600)
            changed.append(f"observations/{date_str}.md")
    return changed


def _count_working_bullets_by_section(md_text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    cur_sec = ""
    for ln in md_text.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            cur_sec = s
            counts.setdefault(cur_sec, 0)
        elif cur_sec and s.startswith("- ") and not s.startswith("- （已确认硬 DDL"):
            counts[cur_sec] = counts.get(cur_sec, 0) + 1
    return counts


def validate_working_md_update(
    old_text: str,
    new_text: str,
    dropped_items: list[dict[str, Any]] | None = None,
    allow_unexplained_drop: bool = False,
) -> tuple[bool, str]:
    text = (new_text or "").strip()
    if "# WORKING" not in text or len(text) < 50 or len(text) > 3200:
        return False, f"working.md 基础校验未通过(len={len(text)}, has_header={'# WORKING' in text})"
    missing_secs = [sec for sec in REQUIRED_WORKING_SECTIONS if sec not in text]
    if missing_secs:
        return False, f"working.md 缺少必需二级标题: {', '.join(missing_secs)}"
    if not old_text.strip() or allow_unexplained_drop:
        return True, ""
    old_c = _count_working_bullets_by_section(old_text)
    new_c = _count_working_bullets_by_section(text)
    core_drops = sum(max(0, old_c.get(sec, 0) - new_c.get(sec, 0)) for sec in REQUIRED_WORKING_SECTIONS[:3])
    valid_drops = [d for d in (dropped_items or []) if isinstance(d, dict) and str(d.get("item") or "").strip()]
    if core_drops > 0 and not valid_drops:
        return False, f"working.md 核心三节减少 {core_drops} 条但 dropped_working_items 为空，已拦截防静默丢失"
    if len(old_text) >= 600 and len(text) < len(old_text) * 0.50 and core_drops > len(valid_drops) + 1:
        return False, f"working.md 字数异常骤降({len(old_text)}->{len(text)})且删条超出审计清单，已熔断拦截"
    return True, ""


def update_profile_proposals(profile_dir: Path, proposals: list[dict[str, Any]]) -> list[str]:
    target = profile_dir / "PROFILE.md"
    if not proposals or not target.is_file():
        return []
    rej_texts = load_rejected_proposal_texts(profile_dir / "state" / "rejected_proposals.json")
    updated, added_cnt, _ = append_section9_proposals(
        target.read_text(encoding="utf-8"), proposals, rejected_texts=rej_texts
    )
    if added_cnt <= 0:
        return []
    atomic_write_text(target, updated, mode=0o600)
    return ["PROFILE.md"]
