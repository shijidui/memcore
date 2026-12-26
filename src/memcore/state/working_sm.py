"""Bounded deterministic L1 state machine (`state/working.json` -> `working.md`).

Guarantees (V4 §3.3 & A-09):
  - `working.json` is the single SSOT; `working.md` is a deterministic rendered view.
  - Active items can NEVER be silently dropped by equal-count replacement; removal requires
    explicit `resolve(item_id, resolution_note)` archiving to `state/working_archive.jsonl`.
  - `emotional_pulse` items stale >10d auto-archive; `mainlines`/`decisions`/`commitments`
    never auto-delete. Rendered `working.md` is strictly bounded to `<= 2100` chars.
"""

from __future__ import annotations

from memcore.timeutil import now_local

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from memcore.config import atomic_write_text

SECTION_SPECS: tuple[tuple[str, str, int], ...] = (
    ("mainlines", "## 近期主线与进展", 6),
    ("decisions", "## 近期在纠结的事 / 待定决策", 5),
    ("commitments", "## 近期承诺与 DDL", 5),
    ("emotional_pulse", "## 近期情绪、作息与生活片段", 5),
)
SECTION_KEYS: tuple[str, ...] = tuple(k for k, _, _ in SECTION_SPECS)
HEADING_TO_SECTION: dict[str, str] = {h: k for k, h, _ in SECTION_SPECS}
SECTION_TO_HEADING: dict[str, str] = {k: h for k, h, _ in SECTION_SPECS}
SECTION_DEFAULT_CAP: dict[str, int] = {k: cap for k, _, cap in SECTION_SPECS}

DATE_PREFIX_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
DDL_NOTE_LINE = "- （已确认硬 DDL 统一由 `life/life.sqlite` 维护并在会话启动时注入，此处仅留阶段计划与未入库的新增日期承诺）"


@dataclass
class WorkingItem:
    item_id: str
    section: str
    topic: str
    summary: str
    entity_ids: list[str] = field(default_factory=list)
    status: str = "active"
    pinned: bool = False
    created_at: str = ""
    updated_at: str = ""


@dataclass
class WorkingState:
    schema_version: int = 1
    updated_at: str = ""
    items: list[WorkingItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "updated_at": self.updated_at,
            "items": [asdict(it) for it in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkingState:
        raw_items = data.get("items") if isinstance(data, dict) else []
        items: list[WorkingItem] = []
        for it in raw_items or []:
            if not isinstance(it, dict):
                continue
            items.append(
                WorkingItem(
                    item_id=str(it.get("item_id") or "").strip(),
                    section=str(it.get("section") or "mainlines").strip(),
                    topic=str(it.get("topic") or "").strip(),
                    summary=str(it.get("summary") or "").strip(),
                    entity_ids=[str(e).strip() for e in (it.get("entity_ids") or []) if str(e).strip()],
                    status=str(it.get("status") or "active").strip(),
                    pinned=bool(it.get("pinned", False)),
                    created_at=str(it.get("created_at") or "").strip(),
                    updated_at=str(it.get("updated_at") or "").strip(),
                )
            )
        return cls(
            schema_version=int(data.get("schema_version", 1)),
            updated_at=str(data.get("updated_at") or "").strip(),
            items=items,
        )


def _today_str(today: str | None = None) -> str:
    return today or now_local().date().isoformat()


def _norm_topic(topic: str) -> str:
    return re.sub(r"[\s`*_：:，,。.;；\-]+", "", topic.strip().lower())


def derive_working_item_id(section: str, topic: str, existing_ids: set[str]) -> str:
    pref = section[:3]
    norm = _norm_topic(topic) or "item"
    salt = 0
    while True:
        key = norm if salt == 0 else f"{norm}#{salt}"
        cand = f"w-{pref}-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:6]}"
        if cand not in existing_ids:
            return cand
        salt += 1


def _extract_topic_and_summary(bullet: str) -> tuple[str, str]:
    clean = bullet.strip()
    for sep in ("：", ": "):
        if sep in clean:
            head, tail = clean.split(sep, 1)
            if 1 <= len(head.strip()) <= 40:
                return head.strip(), tail.strip()
    return clean[:24].strip(), clean


def parse_working_md_to_state(md_text: str, today: str | None = None) -> WorkingState:
    """Losslessly bootstrap existing `working.md` 4 sections into structured `WorkingState`."""
    default_d = _today_str(today)
    m_upd = re.search(r"最后更新[：:]\s*(\d{4}-\d{2}-\d{2})", md_text)
    state_date = m_upd.group(1) if m_upd else default_d

    items: list[WorkingItem] = []
    used_ids: set[str] = set()
    cur_section = ""

    for raw_line in md_text.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            cur_section = HEADING_TO_SECTION.get(line, "")
            continue
        if not cur_section or not line.startswith("- "):
            continue
        body = line[2:].strip()
        if not body or (body.startswith("（已确认硬 DDL") and "life.sqlite" in body):
            continue
        topic, summary = _extract_topic_and_summary(body)
        dates = DATE_PREFIX_RE.findall(body)
        item_date = min(dates[-1], state_date) if dates else state_date
        iid = derive_working_item_id(cur_section, topic, used_ids)
        used_ids.add(iid)
        items.append(
            WorkingItem(
                item_id=iid,
                section=cur_section,
                topic=topic,
                summary=summary,
                entity_ids=[],
                status="active",
                pinned=False,
                created_at=item_date,
                updated_at=item_date,
            )
        )

    return WorkingState(schema_version=1, updated_at=state_date, items=items)


def format_working_archive_jsonl(existing_text: str, new_records: list[dict[str, Any]]) -> str:
    """Purely assemble updated `state/working_archive.jsonl` content in memory (zero disk side effects)."""
    base = existing_text
    if base and not base.endswith("\n"):
        base += "\n"
    appended = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in new_records)
    return base + appended


def apply_working_ops(
    state: WorkingState,
    ops: list[dict[str, Any]],
    today: str | None = None,
) -> dict[str, Any]:
    """Pure in-memory `upsert` / `resolve` state transition returning newly archived records."""
    day = _today_str(today)
    by_id = {it.item_id: it for it in state.items}
    used_ids = set(by_id.keys())
    stats: dict[str, Any] = {"upserted": 0, "resolved": 0, "rejected_ops": [], "archived_records": []}

    for raw_op in ops:
        if not isinstance(raw_op, dict):
            continue
        op_name = str(raw_op.get("op") or "").strip().lower()

        if op_name == "resolve":
            iid = str(raw_op.get("item_id") or "").strip()
            reason = str(raw_op.get("resolution_note") or raw_op.get("reason") or "").strip()
            target = by_id.get(iid)
            if target is None or not reason:
                stats["rejected_ops"].append({"op": raw_op, "reason": "invalid_item_id_or_missing_reason"})
                continue
            target.status = "resolved"
            target.updated_at = day
            state.items = [it for it in state.items if it.item_id != iid]
            by_id.pop(iid, None)
            stats["archived_records"].append(
                {"archived_at": day, "archive_reason": "resolved", "resolution_note": reason, "item": asdict(target)}
            )
            stats["resolved"] += 1

        elif op_name == "upsert":
            section = str(raw_op.get("section") or "mainlines").strip()
            if section not in SECTION_TO_HEADING:
                stats["rejected_ops"].append({"op": raw_op, "reason": f"unknown_section:{section}"})
                continue
            topic = str(raw_op.get("topic") or "").strip()
            summary = str(raw_op.get("summary") or "").strip()
            if not topic or not summary:
                stats["rejected_ops"].append({"op": raw_op, "reason": "missing_topic_or_summary"})
                continue
            eids = [str(e).strip() for e in (raw_op.get("entity_ids") or []) if str(e).strip()]
            iid = str(raw_op.get("item_id") or "").strip()
            existing = by_id.get(iid) if iid else None
            if existing is None:
                norm_t = _norm_topic(topic)
                for cand in state.items:
                    if cand.section == section and _norm_topic(cand.topic) == norm_t:
                        existing = cand
                        break
            if existing is not None:
                existing.topic = topic
                existing.summary = summary if len(summary) <= 600 else ("…" + summary[-599:].lstrip())
                existing.entity_ids = sorted(set(existing.entity_ids) | set(eids))
                if "pinned" in raw_op:
                    existing.pinned = bool(raw_op["pinned"])
                existing.updated_at = day
            else:
                new_id = derive_working_item_id(section, topic, used_ids)
                used_ids.add(new_id)
                new_item = WorkingItem(
                    item_id=new_id,
                    section=section,
                    topic=topic,
                    summary=summary if len(summary) <= 600 else ("…" + summary[-599:].lstrip()),
                    entity_ids=sorted(set(eids)),
                    status="active",
                    pinned=bool(raw_op.get("pinned", False)),
                    created_at=day,
                    updated_at=day,
                )
                state.items.append(new_item)
                by_id[new_id] = new_item
            stats["upserted"] += 1

    if stats["upserted"] or stats["resolved"]:
        state.updated_at = day
    return stats


def archive_expired_pulses(
    state: WorkingState,
    today: str | None = None,
    ttl_days: int = 10,
) -> list[dict[str, Any]]:
    """Pure in-memory expiry of `emotional_pulse` items older than `ttl_days`; returns archive records."""
    ref_d = date.fromisoformat(_today_str(today))
    kept: list[WorkingItem] = []
    archived_records: list[dict[str, Any]] = []
    for it in state.items:
        if it.section == "emotional_pulse" and not it.pinned:
            try:
                it_d = date.fromisoformat(it.updated_at[:10])
                if (ref_d - it_d).days > ttl_days:
                    it.status = "archived"
                    archived_records.append(
                        {"archived_at": ref_d.isoformat(), "archive_reason": f"pulse_ttl_{ttl_days}d", "item": asdict(it)}
                    )
                    continue
            except ValueError:
                pass
        kept.append(it)
    state.items = kept
    return archived_records


def _format_item_line(it: WorkingItem) -> str:
    if it.summary.startswith(it.topic):
        return f"- {it.summary}"
    return f"- {it.topic}：{it.summary}"


def render_working_md(state: WorkingState, max_chars: int = 2100) -> str:
    """Deterministically render `working.md` strictly `<= max_chars` without deleting any state items."""
    by_sec: dict[str, list[WorkingItem]] = {k: [] for k in SECTION_KEYS}
    for it in state.items:
        if it.status == "active" and it.section in by_sec:
            by_sec[it.section].append(it)
    for k in SECTION_KEYS:
        by_sec[k].sort(key=lambda x: (1 if x.pinned else 0, x.updated_at, x.item_id), reverse=True)

    shown_counts: dict[str, int] = {k: min(len(by_sec[k]), SECTION_DEFAULT_CAP[k]) for k in SECTION_KEYS}
    max_line_chars = 180

    def _assemble(line_limit: int) -> str:
        header = (
            "# WORKING · 近期热状态\n\n"
            f"> 自动滚动维护（由 state/working.json 确定性渲染）。最后更新：{state.updated_at or _today_str()}"
        )
        blocks = [header]
        for sec_key, heading, _ in SECTION_SPECS:
            lines = [heading]
            if sec_key == "commitments":
                lines.append(DDL_NOTE_LINE)
            items_all = by_sec[sec_key]
            n_show = shown_counts[sec_key]
            for it in items_all[:n_show]:
                ln = _format_item_line(it)
                if len(ln) > line_limit:
                    prefix = f"- {it.topic}："
                    room = max(20, line_limit - len(prefix) - 1)
                    ln = f"{prefix}…{it.summary[-room:].lstrip()}" if len(prefix) < line_limit - 20 else ln[: max(20, line_limit - 1)].rstrip() + "…"
                lines.append(ln)
            hidden = len(items_all) - n_show
            if hidden > 0:
                lines.append(f"> 另有 {hidden} 项较早活跃记录保存在 state/working.json")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks).strip() + "\n"

    trim_order = ("emotional_pulse", "mainlines", "decisions", "commitments")
    while len(_assemble(max_line_chars)) > max_chars:
        trimmed = False
        for sec_key in trim_order:
            if shown_counts[sec_key] > 1:
                shown_counts[sec_key] -= 1
                trimmed = True
                break
        if not trimmed:
            if max_line_chars > 60:
                max_line_chars -= 20
            else:
                break
    return _assemble(max_line_chars)


def load_working_state(path: Path) -> WorkingState:
    if not path.is_file():
        return WorkingState(schema_version=1, updated_at=_today_str(), items=[])
    return WorkingState.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_working_state(path: Path, state: WorkingState) -> None:
    atomic_write_text(path, json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n", mode=0o600)
