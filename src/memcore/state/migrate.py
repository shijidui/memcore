"""Lossless, idempotent corpus migrator (`memcore migrate --dry-run / --apply`).

Assigns deterministic immutable `mem_id`, `type=`, and `ent=` to legacy observation entries,
preserves all inactive statuses (`superseded`/`expired`/`retracted`) & `src:`, and bootstraps
`working.md` into `state/working.json`.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.retrieval.tokenizer import (
    MEM_COMMENT_RE,
    STATUS_COMMENT_RE,
    strip_provenance_comments,
)
from memcore.state.entities import EntityRegistry
from memcore.state.working_sm import parse_working_md_to_state
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.obs_parser import parse_inline_metadata

CONSTRAINT_RE = re.compile(
    r"严禁|禁止|绝不|不要替我|红线|铁律|硬规则|硬约束|边界|零暗改|先问|先复述|洁癖|必须附带|不可违背"
)
EMOTION_RE = re.compile(
    r"焦虑|好累|疲惫|转不动|发火|爆粗|崩溃|心情|情绪|作息|失眠|紧绷|低幅|压力大|熬夜"
)
DECISION_RE = re.compile(
    r"拍板|决定|选定|定稿|方案|取舍|待拍板|纠结|暂缓|推迟|采用|改用|架构|迁移|重构|否决|放弃"
)
MILESTONE_RE = re.compile(r"上线|考完|完成|建成|通过|交付|同步上游|发布|打通|落地")
PATTERN_RE = re.compile(r"习惯|惯性|偏好|倾向|模式|复现|风格|一贯")


def classify_memory_type(section: str, clean_text: str, has_entity: bool = False) -> str:
    """Deterministic memory_type classifier using objective cues (zero free-text extraction)."""
    if CONSTRAINT_RE.search(clean_text):
        return "hard_constraint"
    if EMOTION_RE.search(clean_text):
        return "emotional_pulse"
    if DECISION_RE.search(clean_text):
        return "project_decision"
    if MILESTONE_RE.search(clean_text):
        return "milestone"
    if PATTERN_RE.search(clean_text):
        return "personal_pattern"
    if section == "观察中" and not has_entity:
        return "personal_pattern"
    return "fact"


def derive_deterministic_mem_id(doc_date: str, clean_text: str, used_ids: set[str]) -> str:
    """Derive collision-safe immutable `YYYYMMDD-<6hex>` mem_id."""
    digits = re.sub(r"\D", "", doc_date)[:8]
    prefix = digits if len(digits) == 8 else "00000000"
    norm = re.sub(r"\s+", " ", clean_text).strip()
    salt = 0
    while True:
        payload = norm if salt == 0 else f"{norm}#{salt}"
        cand = f"{prefix}-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:6]}"
        if cand not in used_ids:
            used_ids.add(cand)
            return cand
        salt += 1


def _extract_legacy_reason(raw_text: str) -> str:
    m = STATUS_COMMENT_RE.search(raw_text)
    if not m:
        return ""
    note = m.group(2).strip().replace('"', "'")
    return note[:80]


def format_mem_comment(
    mem_id: str,
    memory_type: str,
    src: str = "",
    ent: str = "",
    status: str = "active",
    superseded_by: str = "",
    at_date: str = "",
    reason: str = "",
) -> str:
    parts = [f"id={mem_id}", f"type={memory_type}"]
    if src:
        parts.append(f"src={src}")
    if ent:
        parts.append(f"ent={ent}")
    if status != "active":
        parts.append(f"status={status}")
        if superseded_by:
            parts.append(f"by={superseded_by}")
        if at_date:
            parts.append(f"at={at_date}")
        if reason:
            parts.append(f'reason="{reason}"')
    return f"<!-- mem:{' '.join(parts)} -->"


def _migrate_single_entry(
    raw_entry: str,
    doc_date: str,
    section: str,
    registry: EntityRegistry | None,
    used_ids: set[str],
) -> tuple[str, dict[str, Any]]:
    meta = parse_inline_metadata(raw_entry, doc_date)
    if MEM_COMMENT_RE.search(raw_entry) and meta["mem_id"]:
        used_ids.add(meta["mem_id"])
        return raw_entry, {
            "already_migrated": True,
            "mem_id": meta["mem_id"],
            "memory_type": meta["memory_type"],
            "status": meta["status"],
            "entity_ids": [e for e in meta["entity_ids"].split(",") if e],
        }

    clean_text, src_keys = strip_provenance_comments(raw_entry)
    mem_id = derive_deterministic_mem_id(doc_date, clean_text, used_ids)
    ent_list = registry.match_text(clean_text) if registry is not None else []
    mem_type = classify_memory_type(section, clean_text, has_entity=bool(ent_list))
    at_date = meta["retracted_at"] if meta["status"] == "retracted" else meta["valid_until"]
    reason = _extract_legacy_reason(raw_entry) if meta["status"] != "active" else ""

    tag = format_mem_comment(
        mem_id=mem_id,
        memory_type=mem_type,
        src=src_keys,
        ent=",".join(ent_list),
        status=meta["status"],
        superseded_by=meta["superseded_by"],
        at_date=at_date,
        reason=reason,
    )
    migrated = f"{clean_text} {tag}"
    return migrated, {
        "already_migrated": False,
        "mem_id": mem_id,
        "memory_type": mem_type,
        "status": meta["status"],
        "entity_ids": ent_list,
    }


def migrate_observation_markdown(
    path: Path,
    registry: EntityRegistry | None = None,
) -> tuple[str, list[dict[str, Any]], bool]:
    """Return `(new_markdown, entry_reports, changed)` without writing to disk."""
    m_date = re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", path.name)
    doc_date = m_date.group(1) if m_date else path.stem
    orig_text = path.read_text(encoding="utf-8", errors="replace")
    lines = orig_text.splitlines()

    used_ids: set[str] = set()
    reports: list[dict[str, Any]] = []
    out_lines: list[str] = []
    section = ""
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("## "):
            if "今日样本" in stripped:
                section = "样本"
            elif "观察中" in stripped:
                section = "观察中"
            else:
                section = ""
            out_lines.append(line)
            i += 1
            continue

        is_sample_start = section == "样本" and bool(re.match(r"^\d+\.\s+", stripped))
        is_watch_start = section == "观察中" and stripped.startswith("- ")

        if is_sample_start or is_watch_start:
            if is_sample_start:
                m_num = re.match(r"^(\s*\d+\.\s+)(.*)$", line)
                assert m_num is not None
                lead_prefix, first_body = m_num.group(1), m_num.group(2)
            else:
                m_bul = re.match(r"^(\s*-\s+)(.*)$", line)
                assert m_bul is not None
                lead_prefix, first_body = m_bul.group(1), m_bul.group(2)

            # Collect continuation lines belonging to the same bullet
            parts = [first_body]
            j = i + 1
            while j < len(lines):
                nxt = lines[j].strip()
                if not nxt or nxt.startswith("## "):
                    break
                if section == "样本" and re.match(r"^\d+\.\s+", nxt):
                    break
                if section == "观察中" and nxt.startswith("- "):
                    break
                parts.append(nxt)
                j += 1

            raw_entry = " ".join(p.strip() for p in parts if p.strip()).strip()
            migrated_body, rep = _migrate_single_entry(raw_entry, doc_date, section, registry, used_ids)
            rep["file"] = path.name
            reports.append(rep)
            if rep["already_migrated"]:
                out_lines.extend(lines[i:j])
            else:
                out_lines.append(f"{lead_prefix}{migrated_body}")
            i = j
            continue

        out_lines.append(line)
        i += 1

    new_text = "\n".join(out_lines) + ("\n" if orig_text.endswith("\n") else "")
    return new_text, reports, (new_text != orig_text)


def migrate_vault(
    paths: VaultPaths,
    registry: EntityRegistry | None = None,
    apply: bool = False,
    use_daemon: bool = False,
    sock_path: Path | None = None,
) -> dict[str, Any]:
    """Migrate all `observations/*.md` and bootstrap `working.md -> state/working.json`."""
    if registry is None:
        ent_path = paths.state_dir / "entities.json"
        if ent_path.is_file():
            registry = EntityRegistry.from_file(ent_path)

    obs_files = sorted(paths.observations_dir.glob("*.md")) if paths.observations_dir.is_dir() else []
    by_type: dict[str, int] = {}
    by_entity: dict[str, int] = {}
    by_status: dict[str, int] = {}
    pending_writes: dict[Path, str] = {}
    samples: list[dict[str, Any]] = []
    already_migrated = 0
    to_migrate = 0

    for fpath in obs_files:
        new_text, reps, changed = migrate_observation_markdown(fpath, registry=registry)
        if changed:
            pending_writes[fpath] = new_text
        for r in reps:
            if r["already_migrated"]:
                already_migrated += 1
            else:
                to_migrate += 1
            by_type[r["memory_type"]] = by_type.get(r["memory_type"], 0) + 1
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
            for eid in r["entity_ids"]:
                by_entity[eid] = by_entity.get(eid, 0) + 1
            if len(samples) < 8:
                samples.append(r)

    working_items_count = 0
    working_state = None
    if paths.working_md.is_file():
        working_state = parse_working_md_to_state(paths.working_md.read_text(encoding="utf-8"))
        if registry is not None:
            for it in working_state.items:
                it.entity_ids = registry.match_text(f"{it.topic} {it.summary}")
        working_items_count = len(working_state.items)

    sync_res: dict[str, Any] | None = None
    commit_res: dict[str, Any] | None = None
    if apply:
        ssot_writes: dict[Path, str] = dict(pending_writes)
        working_json_path = paths.state_dir / "working.json"
        if working_state is not None and not working_json_path.is_file():
            ssot_writes[working_json_path] = json.dumps(working_state.to_dict(), ensure_ascii=False, indent=2) + "\n"
        committer = FourStepCommitter(
            paths,
            use_daemon=use_daemon,
            sock_path=sock_path,
            lock_timeout=10.0,
        )
        commit_res = committer.commit(ssot_writes=ssot_writes if ssot_writes else None)
        sync_res = commit_res["sync"]

    return {
        "apply": apply,
        "files_scanned": len(obs_files),
        "files_changed": len(pending_writes),
        "total_entries": already_migrated + to_migrate,
        "already_migrated": already_migrated,
        "to_migrate": to_migrate,
        "by_status": by_status,
        "by_type": dict(sorted(by_type.items())),
        "by_entity": dict(sorted(by_entity.items())),
        "working_items": working_items_count,
        "samples": samples,
        "sync": sync_res,
        "commit": commit_res,
    }
