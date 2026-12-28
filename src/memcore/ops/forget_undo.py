"""Reversible soft-retraction (`memcore forget` & `memcore undo`) backed by FourStepCommitter."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local

import hashlib
import json
from contextlib import contextmanager
from dataclasses import asdict
import re
import secrets
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, now_shanghai_str
from memcore.retrieval.tokenizer import MEM_COMMENT_RE, tokenize_for_fts
from memcore.state.proposals import parse_proposals
from memcore.state.working_sm import load_working_state
from memcore.storage.obs_parser import (
    MEM_KV_RE, ObservationChunk, observation_entries, parse_inline_metadata, parse_observation_text,
    safe_reason as encode_reason,
)
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.locks import FileSnapshotGuard, VaultWriteLock
from memcore.ops.tx_git import ConflictError, prepare_write


def _undo_log_path(paths: VaultPaths) -> Path:
    return paths.state_dir / "undo_log.jsonl"


def _impact_records(path: Path, text: str):
    """Follow explicit forget IDs, including tagged lines outside standard headings."""
    def clean_tag(match):
        # Quoted free text such as reason="check src=..." is not provenance.
        fields = [m[0] for m in MEM_KV_RE.finditer(match[1])
                  if m[1] in {"id", "ent", "status", "by", "src"}]
        return " <!-- mem:" + " ".join(fields) + " --> "

    lines = [MEM_COMMENT_RE.sub(clean_tag, line) for line in text.splitlines()]
    doc = f"observations/{path.name}"
    parsed = {c.mem_id: c for c in parse_observation_text("\n".join(lines), doc, path.stem, True)}
    for line in lines:
        tag = MEM_COMMENT_RE.search(line)
        if not tag:
            continue
        mid = parse_inline_metadata(tag[0], path.stem)["mem_id"]
        if not mid:
            continue
        if mid in parsed:
            yield parsed[mid]
        else:
            body = re.sub(r"^\s*(?:\d+\.|[-*])\s+", "", line)
            yield from parse_observation_text("## 今日样本\n1. " + body, doc, path.stem, True)


def _source_keys(span: str) -> set[str]:
    keys = set()
    for part in span.split(","):
        key = re.sub(r"@L\d+-L\d+(?:~v1\..*)?$", "", part.strip())
        if key and key.lower() != "unknown":
            keys.add(key)
    return keys


def _keywords(text: str) -> set[str]:
    return {word for word in tokenize_for_fts(text).split() if len(word) >= 2 and not word.isdigit()}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _possible_references(paths: VaultPaths, target: ObservationChunk) -> dict:
    """Return locators and match reasons only, never copy summaries or proposal bodies."""
    entities = set(filter(None, map(str.strip, target.entity_ids.split(","))))
    terms = _keywords(target.title or target.fact)
    working = []
    for item in load_working_state(paths.state_dir / "working.json").items:
        if item.status != "active":
            continue
        reasons = []
        if entities.intersection(item.entity_ids):
            reasons.append("entity")
        if terms.intersection(_keywords(item.topic)):
            reasons.append("keyword")
        if reasons:
            working.append(dict(item_id=item.item_id, topic=item.topic, matched_by=reasons, item_sha256=_digest(asdict(item))))

    proposals = []
    mid = re.compile(rf"(?<![a-zA-Z0-9_-]){re.escape(target.mem_id)}(?![a-zA-Z0-9_-])")
    if paths.profile_md.is_file():
        for prop in parse_proposals(paths.profile_md.read_text(encoding="utf-8")):
            reasons = []
            if mid.search(prop.raw_line):
                reasons.append("mem_id")
            if terms.intersection(_keywords(prop.raw_line)):
                reasons.append("keyword")
            if reasons:
                proposals.append(dict(index=prop.index, line=prop.line_no + 1, matched_by=reasons, line_sha256=prop.line_sha256))
    return dict(working=working, profile_proposals=proposals)


def _target(path, text, mid):
    """Bind one editable tag to exactly one logical entry, or a standalone legacy line."""
    def ids(tags):
        return [(q or v).strip() for tag in tags for k, q, v in MEM_KV_RE.findall(tag[1]) if k == "id"]

    index = None
    physical = text.splitlines()
    for i, line in enumerate(physical):
        if mid not in line:
            continue
        tags = list(MEM_COMMENT_RE.finditer(line))
        keys = ids(tags)
        if mid in keys:
            if index is not None or len(tags) != 1 or keys != [mid]:
                raise ValueError(f"Ambiguous mem_id: {mid}")
            index = i
    standalone = True
    for start, _, lines in observation_entries(text):
        raw = " ".join(lines)
        contains = index is not None and start <= index < start + len(lines)
        keys = ids(MEM_COMMENT_RE.finditer(raw)) if mid in raw else []
        if contains:
            standalone = False
        if (contains and keys != [mid]) or (not contains and mid in keys):
            raise ValueError(f"Ambiguous mem_id: {mid}")
    if index is None:
        return None
    rows = [c for c in parse_observation_text(text, f"observations/{path.name}", path.stem, True,
                                               wanted_ids={mid}) if c.mem_id == mid]
    if standalone and not rows:
        return index, parse_inline_metadata(physical[index], path.stem)["status"]
    if standalone or len(rows) != 1:
        raise ValueError(f"Ambiguous mem_id: {mid}")
    return index, rows[0].status


def _scan(paths, mid, records=None):
    found = None
    for path in sorted(paths.observations_dir.glob("*.md")):
        text = path.read_bytes().decode()
        if mid in text and (target := _target(path, text, mid)):
            if found:
                raise ValueError(f"Ambiguous mem_id: {mid}")
            found = path, text, *target
        if records is not None:
            records.extend(_impact_records(path, text))
    if not found:
        raise KeyError(f"mem_id not found in observations/: {mid}")
    return found


def inspect_forget_impact(paths: VaultPaths, mem_id: str) -> dict[str, Any]:
    """Read Markdown and state directly. Only the target would be soft-retracted."""
    mid = (mem_id or "").strip()
    if not mid:
        raise ValueError("mem_id must not be empty")
    records = []
    _, original, _, status = _scan(paths, mid, records)
    target_sha256 = hashlib.sha256(original.encode()).hexdigest()
    matches = [c for c in records if c.mem_id == mid]
    if not matches:
        raise KeyError(f"mem_id not found in observations/: {mid}")
    if len(matches) != 1:
        raise ValueError(f"Ambiguous mem_id: {mid}")
    target = matches[0]
    sources = _source_keys(target.source_span)
    upstream, downstream, related = [], [], []
    for chunk in records:
        if chunk is target:
            continue
        ref = dict(mem_id=chunk.mem_id, doc_path=chunk.doc_path, status=chunk.status, content_sha256=chunk.content_hash)
        if chunk.superseded_by == mid:
            upstream.append(ref)
        if target.superseded_by == chunk.mem_id:
            downstream.append(ref)
        if chunk.status == "active" and sources:
            shared = sources.intersection(_source_keys(chunk.source_span))
            if shared:
                related.append(dict(ref, source_keys=sorted(shared)))
    if target.superseded_by and not downstream:
        downstream.append(dict(mem_id=target.superseded_by, doc_path="unknown", status="unknown"))
    impact = {
        "target": dict(mem_id=mid, doc_path=target.doc_path, status=status,
                       source_span=target.source_span or "unknown"),
        "replacement_chain": dict(upstream=upstream, downstream=downstream),
        "same_source": related,
        "possible_references": _possible_references(paths, target),
    }
    # Bind the exact bytes while preserving the original public target shape.
    normalized = dict(impact, target=dict(impact["target"], sha256=target_sha256))
    return dict(ok=True, impact_only=True, **impact, target_sha256=target_sha256, impact_digest=_digest(normalized))


def _mark_line_retracted(line: str, at_date: str, reason: str) -> str:
    safe_reason = encode_reason(reason or "user_forget", 120)

    tag = MEM_COMMENT_RE.search(line)
    fields = []
    end = 0
    for field in MEM_KV_RE.finditer(tag[1]):
        if tag[1][end:field.start()].strip() or (end and field.start() == end) or '"' in (field[3] or ""):
            raise ValueError("Conflicting observation metadata prevents retraction")
        if field[1] not in {"status", "by", "at", "reason"}:
            fields.append(field[0])
        end = field.end()
    if tag[1][end:].strip():
        raise ValueError("Conflicting observation metadata prevents retraction")
    body = " ".join(fields) + f' status=retracted at={at_date} reason="{safe_reason}" '
    return line[:tag.start(1)] + body + line[tag.end(1):]


@contextmanager
def _edit(paths, sync_git, use_daemon, sock_path):
    with VaultWriteLock(paths.write_lock_file, timeout=5):
        prepare_write(paths, ["state/undo_log.jsonl"], sync_git, use_daemon, sock_path)
        guard = FileSnapshotGuard([_undo_log_path(paths), paths.profile_md, paths.state_dir / "working.json",
                                   paths.ssot_rev_file], observations=paths.observations_dir)
        def save(writes, action):
            result = FourStepCommitter(paths, use_daemon=use_daemon, sock_path=sock_path).commit(
                ssot_writes=writes, snapshot_guard=guard, hold_lock=False,
                git_message=f"chore(memcore): {action}" if sync_git else "")
            return {"commit": result, **({"git": result["git"]} if sync_git else {})}
        yield save


def _replace_line(text, index, replacement):
    lines = text.splitlines(keepends=True)
    line = lines[index]
    lines[index] = replacement + line[len(line.splitlines()[0]):]
    return "".join(lines)


@vault_clock
def forget_memory(
    paths: VaultPaths,
    mem_id: str,
    reason: str = "",
    use_daemon: bool = True,
    sock_path: Path | None = None,
    today: str | None = None,
    *, expected_impact_digest: str | None = None, sync_git: bool = False,
) -> dict[str, Any]:
    """Soft-retract a memory entry in-place (never deletes Markdown lines) and record undo tx_id."""
    mid = (mem_id or "").strip()
    if not mid:
        raise ValueError("mem_id must not be empty")
    if not paths.observations_dir.is_dir():
        raise FileNotFoundError(f"observations directory missing: {paths.observations_dir}")

    with _edit(paths, sync_git, use_daemon, sock_path) as save:
        try:
            impact = inspect_forget_impact(paths, mid)
        except KeyError as exc:
            if expected_impact_digest is not None:
                raise ConflictError("forget_impact_stale") from exc
            raise
        if expected_impact_digest is not None and impact["impact_digest"] != expected_impact_digest:
            raise ConflictError("forget_impact_stale")
        target_path = paths.root / impact["target"]["doc_path"]
        orig_text = target_path.read_bytes().decode()
        if hashlib.sha256(orig_text.encode()).hexdigest() != impact["target_sha256"]:
            raise ConflictError("forget_impact_stale")
        if impact["target"]["status"] == "retracted":
            return dict(ok=True, already_retracted=True, mem_id=mid, tx_id="", impact_digest=impact["impact_digest"])
        target_idx, _ = _target(target_path, orig_text, mid)
        prev_line = orig_text.splitlines()[target_idx]
        day = today or now_local().date().isoformat()
        new_line = _mark_line_retracted(prev_line, at_date=day, reason=reason)

        new_md = _replace_line(orig_text, target_idx, new_line)
        if _target(target_path, new_md, mid) != (target_idx, "retracted"):
            raise ValueError("Conflicting observation metadata prevents retraction")

        tx_id = f"tx-{day.replace('-', '')}-{secrets.token_hex(4)}"
        record = dict(tx_id=tx_id, op="forget", mem_id=mid, doc_path=impact["target"]["doc_path"],
                      prev_line=prev_line, new_line=new_line, reason=reason, ts=now_shanghai_str(), undone=False)
        undo_path = _undo_log_path(paths)
        prev_undo = undo_path.read_bytes().decode() if undo_path.is_file() else ""
        if prev_undo and not prev_undo.endswith("\n"):
            prev_undo += "\n"
        new_undo = prev_undo + json.dumps(record, ensure_ascii=False) + "\n"

        result = save({target_path: new_md, undo_path: new_undo}, "forget")
        return dict(ok=True, already_retracted=False, tx_id=tx_id, mem_id=mid, doc_path=record["doc_path"],
                    impact_digest=impact["impact_digest"], **result)


@vault_clock
def undo_transaction(
    paths: VaultPaths,
    tx_id: str,
    use_daemon: bool = True,
    sock_path: Path | None = None,
    *, sync_git: bool = False,
) -> dict[str, Any]:
    """Restore original Markdown line for a recorded `forget` transaction and re-index immediately."""
    tid = (tx_id or "").strip()
    if not tid:
        raise ValueError("tx_id must not be empty")
    with _edit(paths, sync_git, use_daemon, sock_path) as save:
        undo_path = _undo_log_path(paths)
        if not undo_path.is_file():
            raise FileNotFoundError(f"undo log missing: {undo_path}")

        raw_lines = [ln for ln in undo_path.read_text(encoding="utf-8").split("\n") if ln.strip()]
        records: list[dict[str, Any]] = [json.loads(ln) for ln in raw_lines]
        matches = [i for i, r in enumerate(records) if str(r.get("tx_id")) == tid]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous tx_id: {tid}")
        if not matches:
            raise KeyError(f"tx_id not found: {tid}")
        rec = records[matches[0]]
        if rec.get("undone"):
            return {"ok": True, "already_undone": True, "tx_id": tid, "mem_id": rec.get("mem_id", "")}

        doc_path = (paths.root / str(rec["doc_path"])).resolve()
        if not doc_path.is_relative_to(paths.root.resolve()):
            raise ValueError("Undo path escapes vault root")
        if not doc_path.is_file():
            raise FileNotFoundError(f"observation file missing: {doc_path}")

        mid = str(rec["mem_id"])
        matched, orig_text, match_idx, status = _scan(paths, mid)
        if matched != doc_path or status != "retracted":
            raise RuntimeError("Undo conflict: target changed")
        md_lines = orig_text.splitlines()
        new_line_expected = str(rec["new_line"])
        prev_line_expected = str(rec["prev_line"])
        if md_lines[match_idx] != new_line_expected or parse_inline_metadata(prev_line_expected, "")["mem_id"] != mid:
            raise RuntimeError("Undo conflict: retracted line changed or ambiguous")

        restored_md = _replace_line(orig_text, match_idx, prev_line_expected)

        restored = _target(doc_path, restored_md, mid)
        if not restored or restored[0] != match_idx or restored[1] == "retracted":
            raise RuntimeError("Undo conflict: observation metadata changed")
        rec["undone"] = True
        rec["undone_at"] = now_shanghai_str()
        new_undo = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)

        result = save({doc_path: restored_md, undo_path: new_undo}, "undo")
        return dict(ok=True, already_undone=False, tx_id=tid, mem_id=mid, doc_path=rec["doc_path"], **result)
