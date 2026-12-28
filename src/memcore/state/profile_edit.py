"""Lock-guarded structured editing for PROFILE.md §1–§7 (never exposes or mutates §8/§9)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.ingest.redact import redact_sensitive_text
from memcore.mcp.errors import PolicyError
from memcore.ops.tx_git import ConflictError, prepare_write
from memcore.privacy import privacy_policy
from memcore.state.profile_ctl import VALID_SECTIONS, _refresh_section_verify_date_in_lines, today_str
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.locks import FileSnapshotGuard, VaultWriteLock
from memcore.timeutil import vault_clock

_SECTION_HEADING_RE = re.compile(r"^##\s+(?:§\s*)?(\d+)(?!\d)(.*)$")
_ANY_TOP_HEADING_RE = re.compile(r"^#{1,2}(?:\s|$)")
_VERIFY_DATE_RE = re.compile(r"最后核实\s*(\d{4}-\d{2}-\d{2})")
_INJECTED_HEADING_RE = re.compile(r"^#{1,2}(?:\s|$)")
_FORBIDDEN_BREAK_RE = re.compile(r"[\x00\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_MAX_SECTION_BODY_CHARS = 8000


def profile_section_number(heading_line: str) -> int | None:
    """Single source of truth for numbered `## N` / `## § N` headings across UI and MCP projections."""
    m = _SECTION_HEADING_RE.match(heading_line.rstrip("\r\n").lstrip())
    return int(m.group(1)) if m else None


def _strip_verify_suffix(rest: str) -> str:
    cleaned = re.sub(r"[（(][^）)]*最后核实[^）)]*[）)]", "", rest).strip()
    return cleaned.strip("· ").strip()


def _section_spans(lines: list[str]) -> list[tuple[int | None, int, int, int]]:
    """Return `(sec_num_or_None, heading_idx, body_end_idx, next_boundary_idx)` for ALL `#`/`##` headings."""
    headings: list[tuple[int | None, int]] = []
    for idx, line in enumerate(lines):
        stripped = line.rstrip("\r\n").lstrip()
        if not _ANY_TOP_HEADING_RE.match(stripped):
            continue
        headings.append((profile_section_number(stripped), idx))
    spans: list[tuple[int | None, int, int, int]] = []
    for i, (sec_num, start) in enumerate(headings):
        next_h = headings[i + 1][1] if i + 1 < len(headings) else len(lines)
        end = next_h
        for j in range(start + 1, next_h):
            if lines[j].strip() == "---":
                end = j
                break
        spans.append((sec_num, start, end, next_h))
    return spans


def parse_profile_sections(raw: str) -> list[dict[str, Any]]:
    """Parse public PROFILE.md sections (§1–§7 only, stopping before §8/§9; any `#`/`##` ends current body)."""
    lines = raw.splitlines()
    out: list[dict[str, Any]] = []
    for sec_num, start, end, _ in _section_spans(lines):
        if sec_num is None:
            continue
        if sec_num >= 8:
            break
        if not 1 <= sec_num <= 7:
            continue
        heading_line = lines[start]
        m = _SECTION_HEADING_RE.match(heading_line.lstrip())
        rest = m.group(2) if m else ""
        dm = _VERIFY_DATE_RE.search(heading_line)
        body = "\n".join(lines[start + 1 : end]).strip()
        out.append(
            {
                "section": sec_num,
                "heading": heading_line.strip(),
                "title": _strip_verify_suffix(rest) or f"§{sec_num}",
                "verified_at": dm.group(1) if dm else "",
                "editable": sec_num in VALID_SECTIONS,
                "body": body,
            }
        )
    return out


def _validate_section_body(body_text: str) -> str:
    if not isinstance(body_text, str):
        raise ValueError("Section body must be a string")
    if _FORBIDDEN_BREAK_RE.search(body_text):
        raise ValueError("Section body contains disallowed control or Unicode line-break characters")
    if not privacy_policy(body_text).persist:
        raise PolicyError("privacy_blocked")
    normalized = body_text.replace("\r\n", "\n").replace("\r", "\n")
    redacted = redact_sensitive_text(normalized)
    if len(redacted) > _MAX_SECTION_BODY_CHARS:
        raise ValueError("Section body exceeds maximum length")
    for line in redacted.splitlines():
        stripped = line.lstrip()
        if _INJECTED_HEADING_RE.match(stripped):
            raise ValueError("Section body cannot contain level-1 or level-2 Markdown headings (# or ##)")
        if line.strip() == "---":
            raise ValueError("Section body cannot contain horizontal rule separators (---)")
    return redacted.strip("\n")


@vault_clock
def update_profile_section(
    paths: VaultPaths,
    section_num: int,
    body_text: str,
    *,
    expected_profile_sha256: str,
    verify_date: str = "",
    sync_git: bool = False,
    use_daemon: bool = False,
    sock_path: Path | None = None,
) -> dict[str, Any]:
    """Replace one allowed PROFILE.md section (§1,3,4,5,6,7) atomically, preserving non-target bytes verbatim."""
    if type(section_num) is not int or section_num not in VALID_SECTIONS:
        raise ValueError(f"Invalid target section §{section_num}; allowed: {sorted(VALID_SECTIONS)}")
    if not isinstance(expected_profile_sha256, str) or not expected_profile_sha256.strip():
        raise ValueError("expected_profile_sha256 is required")
    clean_body = _validate_section_body(body_text)

    with VaultWriteLock(paths.write_lock_file, timeout=5.0):
        prepare_write(paths, ["PROFILE.md"], sync_git, use_daemon, sock_path)
        guard = FileSnapshotGuard([paths.profile_md, paths.ssot_rev_file])
        if not paths.profile_md.is_file():
            raise FileNotFoundError(paths.profile_md)
        raw_bytes = paths.profile_md.read_bytes()
        cur_sha = hashlib.sha256(raw_bytes).hexdigest()
        if cur_sha != expected_profile_sha256:
            raise ConflictError("profile_version_conflict")

        raw_text = raw_bytes.decode("utf-8")
        raw_lines = raw_text.splitlines(keepends=True)
        spans = _section_spans(raw_lines)
        targets = [sp for sp in spans if sp[0] == section_num]
        if len(targets) != 1:
            raise ValueError(f"Section §{section_num} appears {len(targets)} times in PROFILE.md; refusing to edit")

        # Refuse editing if §8/§9 private headings are malformed or duplicated.
        priv_seen: set[int] = set()
        for sec, h_idx, _, _ in spans:
            if sec is not None and sec >= 8:
                if sec in priv_seen or not re.match(rf"^##\s+{sec}\b", raw_lines[h_idx].rstrip("\r\n")):
                    raise ValueError("Malformed or duplicate private section heading in PROFILE.md; refusing to edit")
                priv_seen.add(sec)

        _, start, end, _ = targets[0]
        raw_heading = raw_lines[start]
        eol = raw_heading[len(raw_heading.rstrip("\r\n")) :] or "\n"
        heading_no_eol = raw_heading.rstrip("\r\n")
        if not re.match(rf"^##\s+{section_num}\b", heading_no_eol):
            raise ValueError(f"Section §{section_num} heading is non-canonical; refusing to edit")

        v_date = verify_date.strip() or today_str()
        heading_block = [heading_no_eol]
        if not _refresh_section_verify_date_in_lines(heading_block, section_num, v_date):
            raise ValueError(f"Failed to refresh verify date for section §{section_num}")

        prefix_text = "".join(raw_lines[:start])
        suffix_text = "".join(raw_lines[end:])
        body_lines = clean_body.split("\n") if clean_body else []
        rebuilt_section = heading_block[0] + eol
        if body_lines:
            rebuilt_section += eol + eol.join(body_lines) + eol
        if suffix_text:
            rebuilt_section += eol
        new_text = prefix_text + rebuilt_section + suffix_text

        # Strict invariants: non-target regions unchanged byte-for-byte and section list intact.
        if not new_text.startswith(prefix_text) or (suffix_text and not new_text.endswith(suffix_text)):
            raise RuntimeError("Profile section rewrite boundary check failed")
        before_ids = [s["section"] for s in parse_profile_sections(raw_text)]
        after_secs = parse_profile_sections(new_text)
        if [s["section"] for s in after_secs] != before_ids:
            raise ValueError("Profile section round-trip changed document structure")
        updated_sec = next((s for s in after_secs if s["section"] == section_num), None)
        if updated_sec is None or updated_sec["body"] != clean_body.strip():
            raise ValueError("Profile section round-trip content mismatch")

        result = FourStepCommitter(paths, use_daemon=use_daemon, sock_path=sock_path).commit(
            ssot_writes={paths.profile_md: new_text},
            snapshot_guard=guard,
            hold_lock=False,
            git_message=f"chore(memcore): update profile section {section_num}" if sync_git else "",
        )
        out: dict[str, Any] = {
            "ok": True,
            "action": "profile_section_updated",
            "section": section_num,
            "verify_date": v_date,
            "profile_sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
        }
        if sync_git:
            out["git"] = result["git"]
        return out
