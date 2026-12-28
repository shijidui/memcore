"""Lock-guarded manual memory creation (`memcore remember` & Web UI) with cross-day idempotency."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.ingest.redact import redact_sensitive_text
from memcore.mcp.errors import PolicyError
from memcore.ops.tx_git import ConflictError, prepare_write
from memcore.privacy import privacy_policy
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.locks import FileSnapshotGuard, VaultWriteLock
from memcore.storage.obs_parser import (
    NUMBERED_ENTRY,
    checked_append,
    parse_observation_file,
    parse_observation_text,
    single_line,
)
from memcore.timeutil import now_local, vault_clock

VALID_MEMORY_TYPES = (
    "fact",
    "preference",
    "project_decision",
    "hard_constraint",
    "milestone",
    "emotional_pulse",
    "lifestyle",
)
VALID_SECTIONS = ("样本", "观察中")
_ENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_TITLE_CHARS = 160
_MAX_FACT_CHARS = 2000


def _clean_entities(entity_ids: Sequence[str]) -> list[str]:
    if isinstance(entity_ids, (str, bytes)):
        raise ValueError("entity_ids must be a sequence of strings")
    cleaned: list[str] = []
    for raw in entity_ids:
        if not isinstance(raw, str):
            raise ValueError("entity_ids must contain strings")
        item = raw.strip()
        if not item:
            continue
        if not _ENTITY_RE.fullmatch(item):
            raise ValueError(f"Invalid entity_id: {item}")
        if item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > 16:
        raise ValueError("Too many entity_ids (max 16)")
    return cleaned


def _manual_id_from_key(idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
    return f"u-{digest}"


def _find_by_id(paths: VaultPaths, mem_id: str):
    if not paths.observations_dir.is_dir():
        return None
    for path in sorted(paths.observations_dir.glob("*.md")):
        if path.resolve() != path:
            continue
        for chunk in parse_observation_file(path, paths.root, include_inactive=True):
            if chunk.mem_id == mem_id:
                return chunk
    return None


def _insert_entry(orig_text: str, day: str, section: str, body: str, tag: str) -> str:
    heading = "## 今日样本" if section == "样本" else "## 观察中"
    if not orig_text.strip():
        entry = f"1. {body} {tag}" if section == "样本" else f"- {body} {tag}"
        return f"# {day} 观察记录\n\n{heading}\n{entry}\n"

    lines = orig_text.splitlines()
    sec_start = -1
    sec_end = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## "):
            if sec_start != -1:
                sec_end = idx
                break
            if (section == "样本" and "今日样本" in stripped) or (section == "观察中" and "观察中" in stripped):
                sec_start = idx

    if sec_start == -1:
        entry = f"1. {body} {tag}" if section == "样本" else f"- {body} {tag}"
        out = orig_text.rstrip() + f"\n\n{heading}\n{entry}\n"
        return out

    max_num = 0
    if section == "样本":
        for line in lines[sec_start + 1 : sec_end]:
            m = NUMBERED_ENTRY.match(line.strip())
            if m:
                max_num = max(max_num, int(m.group(0).split(".", 1)[0]))
        entry = f"{max_num + 1}. {body} {tag}"
    else:
        entry = f"- {body} {tag}"

    insert_at = sec_end
    while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, entry)
    return "\n".join(lines).rstrip() + "\n"


def _verify_roundtrip(
    orig_text: str,
    updated_text: str,
    rel_path: str,
    day: str,
    mem_id: str,
    *,
    expected_title: str,
    expected_fact: str,
    expected_type: str,
    expected_entities: list[str],
    expected_section: str,
) -> None:
    checked_append(orig_text, updated_text, day, mem_id)
    parsed = parse_observation_text(updated_text, rel_path, day, include_inactive=True)
    matches = [c for c in parsed if c.mem_id == mem_id]
    if len(matches) != 1:
        raise ValueError("Observation round-trip produced ambiguous record")
    chunk = matches[0]
    parsed_eids = [e.strip() for e in chunk.entity_ids.split(",") if e.strip()]
    if (
        chunk.status != "active"
        or chunk.memory_type != expected_type
        or parsed_eids != expected_entities
        or chunk.title != expected_title
        or chunk.fact != expected_fact
        or chunk.inference != ""
        or chunk.section != expected_section
    ):
        raise ValueError(
            "Memory text contains reserved Markdown structure (such as **title**, →, HTML comments, or superseded by=)"
        )


@vault_clock
def remember_memory(
    paths: VaultPaths,
    fact: str,
    *,
    title: str = "",
    memory_type: str = "fact",
    entity_ids: Sequence[str] = (),
    section: str = "样本",
    idempotency_key: str = "",
    sync_git: bool = False,
    use_daemon: bool = True,
    sock_path: Path | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """Append a user-authored memory through FourStepCommitter with cross-day deterministic idempotency."""
    if not isinstance(fact, str) or not isinstance(title, str) or not isinstance(idempotency_key, str):
        raise ValueError("Invalid text field")
    if memory_type not in VALID_MEMORY_TYPES:
        raise ValueError(f"Invalid memory_type: {memory_type}")
    if section not in VALID_SECTIONS:
        raise ValueError(f"Invalid section: {section}")
    if not privacy_policy(fact).persist or not privacy_policy(title).persist:
        raise PolicyError("privacy_blocked")

    if "<!--" in fact or "-->" in fact or "<!--" in title or "-->" in title:
        raise ValueError("Memory text cannot contain HTML comments (<!-- or -->)")

    clean_eids = _clean_entities(entity_ids)
    clean_title = single_line(redact_sensitive_text(title.strip()))
    clean_fact = single_line(redact_sensitive_text(fact.strip()))
    if not clean_fact:
        raise ValueError("fact must not be empty")
    if len(clean_title) > _MAX_TITLE_CHARS or len(clean_fact) > _MAX_FACT_CHARS:
        raise ValueError("Memory text exceeds maximum length")
    if "**" in clean_title or "→" in clean_title or "→" in clean_fact:
        raise ValueError("Memory text contains reserved formatting tokens (** or →)")

    day = (today or now_local().date().isoformat()).strip()
    if not _DATE_RE.fullmatch(day):
        raise ValueError("Invalid date format (expected YYYY-MM-DD)")

    norm_key = idempotency_key.strip()
    if len(norm_key) > 256:
        raise ValueError("idempotency_key exceeds maximum length")

    paths.observations_dir.mkdir(parents=True, exist_ok=True)
    doc_path = paths.observations_dir / f"{day}.md"
    if doc_path.resolve() != doc_path:
        raise ValueError("Refusing linked observation file")
    rel_doc = f"observations/{day}.md"

    with VaultWriteLock(paths.write_lock_file, timeout=5.0):
        prepare_write(paths, [rel_doc], sync_git, use_daemon, sock_path)
        guard = FileSnapshotGuard([doc_path, paths.ssot_rev_file], observations=paths.observations_dir)

        if norm_key:
            mem_id = _manual_id_from_key(norm_key)
            existing = _find_by_id(paths, mem_id)
            if existing is not None:
                if existing.status != "active":
                    raise ConflictError("idempotency_conflict_inactive")
                existing_eids = [e.strip() for e in existing.entity_ids.split(",") if e.strip()]
                same = (
                    existing.title == clean_title
                    and existing.fact == clean_fact
                    and existing.memory_type == memory_type
                    and existing_eids == clean_eids
                    and existing.section == section
                )
                if not same:
                    raise ConflictError("idempotency_conflict")
                return {
                    "ok": True,
                    "action": "remember",
                    "idempotent_replay": True,
                    "mem_id": existing.mem_id,
                    "doc_date": existing.doc_date,
                    "doc_path": existing.doc_path,
                    "section": existing.section,
                    "title": existing.title,
                    "fact": existing.fact,
                    "memory_type": existing.memory_type,
                    "entity_ids": existing_eids,
                    "git": {"state": "unchanged", "committed": False, "pushed": False},
                }
        else:
            mem_id = f"{day.replace('-', '')}-u{secrets.token_hex(6)}"
            while _find_by_id(paths, mem_id) is not None:
                mem_id = f"{day.replace('-', '')}-u{secrets.token_hex(6)}"

        orig_text = doc_path.read_bytes().decode("utf-8") if doc_path.is_file() else ""
        body = f"**{clean_title}** {clean_fact}" if clean_title else clean_fact
        tag_parts = [f"id={mem_id}", f"type={memory_type}", "src=manual:user"]
        if clean_eids:
            tag_parts.append("ent=" + ",".join(clean_eids))
        tag = f"<!-- mem:{' '.join(tag_parts)} -->"
        updated_text = _insert_entry(orig_text, day, section, body, tag)

        _verify_roundtrip(
            orig_text,
            updated_text,
            rel_doc,
            day,
            mem_id,
            expected_title=clean_title,
            expected_fact=clean_fact,
            expected_type=memory_type,
            expected_entities=clean_eids,
            expected_section=section,
        )

        commit = FourStepCommitter(paths, use_daemon=use_daemon, sock_path=sock_path).commit(
            ssot_writes={doc_path: updated_text},
            snapshot_guard=guard,
            hold_lock=False,
            git_message=f"chore(memcore): remember {mem_id}" if sync_git else "",
        )
        out: dict[str, Any] = {
            "ok": True,
            "action": "remember",
            "idempotent_replay": False,
            "mem_id": mem_id,
            "doc_date": day,
            "doc_path": rel_doc,
            "section": section,
            "title": clean_title,
            "fact": clean_fact,
            "memory_type": memory_type,
            "entity_ids": clean_eids,
            "commit": commit,
        }
        if sync_git:
            out["git"] = commit["git"]
        return out
