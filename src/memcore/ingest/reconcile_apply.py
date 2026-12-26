"""Plan immutable observation IDs and validate replacements against the staged vault."""
from __future__ import annotations

from memcore.timeutil import now_local

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memcore.config import VaultPaths
from memcore.retrieval.tokenizer import MEM_COMMENT_RE
from memcore.state.migrate import derive_deterministic_mem_id, format_mem_comment
from memcore.state.proposals import append_section9_proposals, load_rejected_proposal_texts
from memcore.storage.obs_parser import checked_append, parse_inline_metadata, safe_reason as encode_reason, single_line

if TYPE_CHECKING:
    from memcore.ingest.reconciler import ReconcileDecision


def observation_body(cand):
    title = f"**{single_line(cand.title)}** " if cand.title else ""
    inf = f" → {single_line(cand.inference).lstrip('→ ').strip()}" if cand.inference else ""
    return f"{title}{single_line(cand.fact)}{inf}".strip()


def disk_ids(paths):
    owners = {}
    for path in paths.observations_dir.glob("*.md"):
        for match in MEM_COMMENT_RE.finditer(path.read_text(encoding="utf-8")):
            mid = parse_inline_metadata(match.group(), path.stem)["mem_id"]
            if not mid:
                continue
            if mid in owners:
                raise ValueError("Duplicate observation ID")
            owners[mid] = path
    return owners


def _mark_mem_id_superseded(md_text: str, old_mem_id: str, new_mem_id: str, at_date: str, reason: str) -> tuple[str, bool]:
    """Update existing line's `<!-- mem:id=old_mem_id ... -->` in-place while preserving immutable mem_id."""
    safe_reason = encode_reason(reason or "updated", 80)
    changed = False
    out_lines: list[str] = []
    for line in md_text.splitlines():
        tag = MEM_COMMENT_RE.search(line)
        if tag and parse_inline_metadata(tag.group(), at_date)["mem_id"] == old_mem_id:
            if changed or old_mem_id == new_mem_id or parse_inline_metadata(line, at_date)["status"] != "active":
                raise ValueError("Invalid or inactive supersession target")

            def _patch(m: re.Match[str]) -> str:
                body = m.group(1).strip()
                body = re.sub(r'\s+status=[^\s]+|\s+by=[^\s]+|\s+at=[^\s]+|\s+reason="[^"]*"', "", body).strip()
                return f' <!-- mem:{body} status=superseded by={new_mem_id} at={at_date} reason="{safe_reason}" -->'

            out_lines.append(MEM_COMMENT_RE.sub(_patch, line, count=1))
            changed = True
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if md_text.endswith("\n") or not md_text else ""), changed


def _append_observation_line(md_text: str, doc_date: str, section: str, line_body: str) -> str:
    if not md_text.strip():
        md_text = f"# 观察日志 · {doc_date}\n\n## 今日样本\n\n## 观察中（未到门槛）\n"
    lines = md_text.splitlines()
    if section == "watching":
        idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("## 观察中")), -1)
        if idx < 0:
            lines.extend(["", "## 观察中（未到门槛）", f"- {line_body}"])
        else:
            lines.append(f"- {line_body}")
    else:
        idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("## 今日样本")), -1)
        watch_idx = next((i for i, ln in enumerate(lines) if ln.strip().startswith("## 观察中")), len(lines))
        if idx < 0:
            lines.extend(["", "## 今日样本", "", f"1. {line_body}"])
        else:
            existing_nums = [int(m.group(1)) for ln in lines[idx:watch_idx] if (m := re.match(r"^\s*(\d+)\.\s+", ln))]
            next_num = (max(existing_nums) + 1) if existing_nums else 1
            insert_at = watch_idx
            while insert_at > idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, f"{next_num}. {line_body}")
    return "\n".join(lines).rstrip() + "\n"


def prepare_reconcile_writes(
    decisions: list[ReconcileDecision],
    paths: VaultPaths,
    today: str | None = None,
    extra_proposals: list[dict[str, Any]] | None = None,
) -> tuple[dict[Path, str], list[str]]:
    """Compute SSOT Markdown updates for ADD / SUPERSEDE / CONFLICT_FLAG + §9 proposals."""
    day = today or now_local().date().isoformat()
    buffers: dict[Path, str] = {}
    originals: dict[Path, str] = {}
    used_ids: set[str] = set()
    created_ids: list[str] = []
    section9_proposals: list[dict[str, Any]] = list(extra_proposals or [])

    def _read_buf(p: Path) -> str:
        if p not in originals:
            originals[p] = p.read_text(encoding="utf-8") if p.is_file() else ""
        return buffers.get(p, originals[p])

    owners = disk_ids(paths)
    used_ids.update(owners)

    for dec in decisions:
        if dec.action == "NOOP":
            continue
        cand = dec.candidate
        obs_path = paths.observations_dir / f"{cand.event_date or day}.md"
        if dec.action == "CONFLICT_FLAG":
            if dec.old_mem_id not in owners:
                raise ValueError("Missing conflict target")
            section9_proposals.append(dict(
                content=cand.fact,
                evidence=f"冲突对比 {dec.old_mem_id}（{cand.event_date or day}）",
                rationale=dec.reason or "与既有记忆存在矛盾，需本人裁决",
                risk="可能为阶段性波动而非长期画像变更",
            ))
            continue
        if dec.action not in ("ADD", "SUPERSEDE"):
            raise ValueError("Unexpected reconciliation action")
        clean_obj = observation_body(cand)
        if dec.new_mem_id:
            new_id = dec.new_mem_id
            if new_id in used_ids or not re.fullmatch(r"[0-9]{8}-[a-f0-9]{6}", new_id):
                raise ValueError("Duplicate or malformed new observation ID")
            used_ids.add(new_id)
        else:
            new_id = derive_deterministic_mem_id(cand.event_date or day, clean_obj, used_ids)

        if dec.action == "SUPERSEDE":
            # owners indexes both disk records and earlier additions to buffers.
            old_path = owners.get(dec.old_mem_id)
            if not old_path or dec.old_mem_id == new_id:
                raise ValueError("Missing or cyclic supersession target")
            patched, did = _mark_mem_id_superseded(_read_buf(old_path), dec.old_mem_id, new_id, day, dec.reason)
            if not did:
                raise ValueError("Unpatchable supersession target")
            buffers[old_path] = patched

        tag = format_mem_comment(
            new_id, cand.memory_type, src=cand.span_tag or cand.source_id,
            ent=",".join(cand.entity_ids), status="active",
        )
        entry_body = f"{clean_obj} {tag}"

        original = _read_buf(obs_path)
        updated = _append_observation_line(original, cand.event_date or day, cand.section, entry_body)
        buffers[obs_path] = checked_append(original, updated, cand.event_date or day, new_id)
        owners[new_id] = obs_path
        created_ids.append(new_id)

    if section9_proposals:
        rejected_texts = load_rejected_proposal_texts(paths.state_dir / "rejected_proposals.json")
        cur_prof = _read_buf(paths.profile_md)
        updated_prof, added_cnt, _suppressed = append_section9_proposals(
            cur_prof, section9_proposals, rejected_texts=rejected_texts
        )
        if added_cnt > 0:
            buffers[paths.profile_md] = updated_prof

    return {p: s for p, s in buffers.items() if s != originals[p]}, created_ids
