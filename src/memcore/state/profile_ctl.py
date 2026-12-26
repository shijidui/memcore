"""Lock-guarded PROFILE.md §9 proposal adjudication & section verification controller (`memcore profile`)."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local

import argparse
import json
import re
import hashlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, atomic_write_text
from memcore.retrieval.client import embed_via_daemon
from memcore.storage.locks import FileSnapshotGuard, VaultWriteLock
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.ops.tx_git import ConflictError, prepare_write
from memcore.state.proposals import (
    ProposalItem, append_section9_proposals, load_rejected_proposal_texts, parse_proposals,
)

VALID_SECTIONS = {1, 3, 4, 5, 6, 7}


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def _refresh_section_verify_date_in_lines(lines: list[str], section_num: int, verify_date: str) -> bool:
    pat = re.compile(rf"^(##\s+{section_num}\b.*)$")
    for idx, ln in enumerate(lines):
        if not pat.match(ln):
            continue
        if re.search(r"最后核实\s*\d{4}-\d{2}-\d{2}", ln):
            new_ln = re.sub(r"最后核实\s*\d{4}-\d{2}-\d{2}", f"最后核实 {verify_date}", ln)
        elif ln.rstrip().endswith("）"):
            new_ln = ln.rstrip()[:-1] + f" · 最后核实 {verify_date}）"
        else:
            new_ln = ln.rstrip() + f"（最后核实 {verify_date}）"
        lines[idx] = new_ln
        return True
    return False


def _remove_proposal_line(lines: list[str], line_no: int) -> list[str]:
    new_lines = lines[:line_no] + lines[line_no + 1 :]
    s9_idx = next((i for i, ln in enumerate(new_lines) if re.match(r"^##\s+9\b", ln)), -1)
    if s9_idx != -1:
        end_idx = next((i for i in range(s9_idx + 1, len(new_lines)) if new_lines[i].startswith("## ")), len(new_lines))
        remaining = [ln for ln in new_lines[s9_idx + 1 : end_idx] if re.match(r"^-\s*\[\s*\]\s*", ln.strip())]
        if not remaining and not any(ln.strip() == "（暂无）" for ln in new_lines[s9_idx + 1 : end_idx]):
            insert_at = end_idx
            while insert_at > s9_idx + 1 and not new_lines[insert_at - 1].strip():
                insert_at -= 1
            new_lines.insert(insert_at, "")
            new_lines.insert(insert_at + 1, "（暂无）")
    return new_lines


def _insert_bullet_into_section(lines: list[str], section_num: int, bullet_line: str) -> bool:
    sec_start = -1
    sec_end = len(lines)
    for i, ln in enumerate(lines):
        if re.match(rf"^##\s+{section_num}\b", ln):
            sec_start = i
            continue
        if sec_start != -1 and (ln.startswith("## ") or ln.strip() == "---"):
            sec_end = i
            break
    if sec_start == -1:
        return False
    insert_at = sec_end
    while insert_at > sec_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, bullet_line)
    return True


def _rejection_text(paths, content, reason, embed):
    rej_path = paths.state_dir / "rejected_proposals.json"
    existing = []
    if rej_path.is_file():
        raw = json.loads(rej_path.read_bytes())
        if not isinstance(raw, dict) or not isinstance(raw.get("rejected"), list):
            raise ValueError("Malformed rejection log")
        existing = [dict(content=x) if isinstance(x, str) else x for x in raw["rejected"]]
    norm = re.sub(r"\s+", "", content.lower())
    existing = [x for x in existing if re.sub(r"\s+", "", str(x.get("content") or "").lower()) != norm]
    entry: dict[str, Any] = {"content": content, "reason": reason, "rejected_at": today_str()}
    if embed:
        vecs = embed_via_daemon([content], sock_path=paths.sock_path, is_query=False, timeout=1.0)
        if vecs and vecs[0]:
            entry["vec"] = [round(float(x), 6) for x in vecs[0]]
    existing.append(entry)
    return json.dumps({"schema_version": 1, "rejected": existing}, ensure_ascii=False, indent=2) + "\n"


@vault_clock
def record_rejected_proposal(profile_dir: Path | str, content: str, reason: str = "", embed: bool = True) -> Path:
    paths = VaultPaths.from_dir(profile_dir)
    path = paths.state_dir / "rejected_proposals.json"
    with VaultWriteLock(paths.write_lock_file, timeout=5):
        prepare_write(paths, [], False, False)
        atomic_write_text(path, _rejection_text(paths, content, reason, embed))
    return path


def profile_version_sha256(paths: VaultPaths) -> str:
    return hashlib.sha256(paths.profile_md.read_bytes()).hexdigest()


def list_proposals(profile_dir: Path | str) -> dict:
    data = VaultPaths.from_dir(profile_dir).profile_md.read_bytes()
    fields = ("index", "proposal_id", "line_sha256", "content", "evidence", "rationale", "risk")
    rows = [{key: getattr(item, key) for key in fields} for item in parse_proposals(data.decode())]
    return dict(profile_sha256=hashlib.sha256(data).hexdigest(), pending_count=len(rows), proposals=rows)


@contextmanager
def _edit(profile_dir, sync_git, use_daemon, expected=None):
    paths = VaultPaths.from_dir(profile_dir)
    with VaultWriteLock(paths.write_lock_file, timeout=5):
        prepare_write(paths, ["PROFILE.md", "state/rejected_proposals.json"], sync_git, use_daemon)
        guard = FileSnapshotGuard([paths.profile_md, paths.state_dir / "rejected_proposals.json", paths.ssot_rev_file])
        data = paths.profile_md.read_bytes() if paths.profile_md.is_file() else b""
        version = hashlib.sha256(data).hexdigest()
        if expected is not None and version != expected:
            raise ConflictError("profile_version_conflict")

        def save(text, action, target, **extra):
            writes = {paths.profile_md: text}
            if action == "rejected":
                writes[paths.state_dir / "rejected_proposals.json"] = _rejection_text(
                    paths, target.content, extra["reason"], extra.pop("embed"))
            result = FourStepCommitter(paths, use_daemon=use_daemon).commit(
                ssot_writes=writes, snapshot_guard=guard, hold_lock=False,
                git_message=f"chore(memcore): proposal {action}" if sync_git else "")
            if sync_git:
                extra["git"] = result["git"]
            return dict(ok=True, action=action, index=target.index, proposal_id=target.proposal_id,
                        profile_sha256=hashlib.sha256(text.encode()).hexdigest(), **extra)

        yield paths, data.decode(), save


def _target(raw, index, proposal_id) -> ProposalItem:
    for item in parse_proposals(raw):
        if proposal_id is not None and proposal_id != item.proposal_id:
            continue
        if index == item.index or (index is None and proposal_id is not None):
            return item
    raise ConflictError("proposal_not_found")


@vault_clock
def approve_proposal(
    profile_dir: Path | str, index: int | None = None, section_num: int | None = None,
    custom_text: str = "", verify_date: str = "", *, proposal_id: str | None = None,
    expected_profile_sha256: str | None = None, sync_git: bool = False, use_daemon: bool = False,
) -> dict[str, Any]:
    if section_num not in VALID_SECTIONS:
        raise ValueError(f"Invalid target section §{section_num}; allowed: {sorted(VALID_SECTIONS)}")
    with _edit(profile_dir, sync_git, use_daemon, expected_profile_sha256) as (_, raw, save):
        target = _target(raw, index, proposal_id)
        v_date = verify_date or today_str()
        final_content = (custom_text.strip() or target.content).lstrip("- ").strip()
        bullet = f"- {final_content}（{v_date} 本人确认）"
        lines = _remove_proposal_line(raw.splitlines(), target.line_no)
        if not _insert_bullet_into_section(lines, section_num, bullet):
            raise ValueError(f"Section §{section_num} heading not found in PROFILE.md")
        _refresh_section_verify_date_in_lines(lines, section_num, v_date)
        return save("\n".join(lines).rstrip() + "\n", "approved", target,
                    section=section_num, verify_date=v_date, bullet=bullet)


@vault_clock
def reject_proposal(
    profile_dir: Path | str, index: int | None = None, reason: str = "", embed: bool = True,
    *, proposal_id: str | None = None, expected_profile_sha256: str | None = None,
    sync_git: bool = False, use_daemon: bool = False,
) -> dict[str, Any]:
    with _edit(profile_dir, sync_git, use_daemon, expected_profile_sha256) as (paths, raw, save):
        target = _target(raw, index, proposal_id)
        lines = _remove_proposal_line(raw.splitlines(), target.line_no)
        return save("\n".join(lines).rstrip() + "\n", "rejected", target, content=target.content,
                    reason=reason, embed=embed, recorded_in=str(paths.state_dir / "rejected_proposals.json"))


@vault_clock
def append_proposal(
    profile_dir: Path | str, content: str, evidence: str, rationale: str = "", risk: str = "",
    *, sync_git: bool = False, use_daemon: bool = False,
) -> dict:
    with _edit(profile_dir, sync_git, use_daemon) as (paths, raw, save):
        rejected = load_rejected_proposal_texts(paths.state_dir / "rejected_proposals.json")
        proposal = dict(content=content, evidence=evidence, rationale=rationale, risk=risk)
        text, added, suppressed = append_section9_proposals(raw, [proposal], rejected)
        if not added:
            return dict(ok=True, action="suppressed", added=0, suppressed=suppressed,
                        profile_sha256=hashlib.sha256(raw.encode()).hexdigest())
        return save(text, "appended", parse_proposals(text)[-1], added=added, suppressed=0)


@vault_clock
def verify_section(
    profile_dir: Path | str,
    section_num: int,
    verify_date: str = "",
) -> dict[str, Any]:
    if section_num not in VALID_SECTIONS:
        raise ValueError(f"Invalid section §{section_num}; allowed: {sorted(VALID_SECTIONS)}")
    paths = VaultPaths.from_dir(profile_dir)
    with VaultWriteLock(paths.write_lock_file, timeout=5.0):
        prepare_write(paths, [], False, False)
        lines = paths.profile_md.read_text(encoding="utf-8").splitlines()
        v_date = verify_date or today_str()
        if not _refresh_section_verify_date_in_lines(lines, section_num, v_date):
            raise ValueError(f"Section §{section_num} heading not found in PROFILE.md")
        atomic_write_text(paths.profile_md, "\n".join(lines).rstrip() + "\n", mode=0o600)
    return {"ok": True, "section": section_num, "verify_date": v_date}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="PROFILE.md §9 proposal & section verification controller")
    p.add_argument("--profile-dir", "--vault", dest="profile_dir", default="")
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("proposals", help="List, approve, or reject §9 proposals")
    sp = pp.add_subparsers(dest="action", required=True)
    sp.add_parser("list")
    pa = sp.add_parser("approve")
    pa.add_argument("--index", type=int, required=True)
    pa.add_argument("--section", type=int, required=True, choices=sorted(VALID_SECTIONS))
    pa.add_argument("--text", type=str, default="")
    pa.add_argument("--date", type=str, default="")
    pr = sp.add_parser("reject")
    pr.add_argument("--index", type=int, required=True)
    pr.add_argument("--reason", type=str, default="")
    pr.add_argument("--no-embed", action="store_true")
    pv = sub.add_parser("verify", help="Refresh per-section verification date")
    pv.add_argument("--section", type=int, required=True, choices=sorted(VALID_SECTIONS))
    pv.add_argument("--date", type=str, default="")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = VaultPaths.from_dir(args.profile_dir or None)
    if args.cmd == "proposals":
        if args.action == "list":
            print(json.dumps(list_proposals(paths.root), ensure_ascii=False, indent=2))
            return 0
        if args.action == "approve":
            print(json.dumps(approve_proposal(paths.root, args.index, args.section, args.text, args.date), ensure_ascii=False, indent=2))
            return 0
        if args.action == "reject":
            print(json.dumps(reject_proposal(paths.root, args.index, args.reason, embed=not args.no_embed), ensure_ascii=False, indent=2))
            return 0
    elif args.cmd == "verify":
        print(json.dumps(verify_section(paths.root, args.section, args.date), ensure_ascii=False, indent=2))
        return 0
    return 1
