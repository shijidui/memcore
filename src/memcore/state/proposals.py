"""PROFILE.md §9 4-column proposal formatting and pure-text anti-recurrence suppression.

Enforces `bin/profile_ctl.py` 4-column format:
  `- [ ] content | evidence | rationale | risk`
Removes `（暂无）` placeholder on insert and filters against `state/rejected_proposals.json`
using pure text normalization and character bigram Jaccard (>= 0.55), never storing vectors.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
import re
from pathlib import Path
from typing import Any

NORM_RE = re.compile(r"[\s，。！？、：；,.!?;:\"'`()（）\[\]【】\-—]+")


def _norm_text(text: str) -> str:
    return NORM_RE.sub("", (text or "").lower())


def _char_bigrams(norm: str) -> set[str]:
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def load_rejected_proposal_texts(rejected_path: Path) -> list[str]:
    """Read pure-text contents from `state/rejected_proposals.json` (ignoring any legacy vectors)."""
    if not rejected_path.is_file():
        return []
    try:
        raw = json.loads(rejected_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = raw.get("rejected") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    texts: list[str] = []
    for item in entries:
        if isinstance(item, dict):
            c = str(item.get("content") or "").strip()
            if c:
                texts.append(c)
        elif isinstance(item, str) and item.strip():
            texts.append(item.strip())
    return texts


def is_proposal_suppressed(
    content: str,
    rejected_texts: list[str],
    bigram_jaccard_thresh: float = 0.45,
) -> bool:
    """Return True if `content` matches any rejected or existing proposal via text/bigram similarity."""
    nc = _norm_text(content)
    if not nc:
        return True
    cb = _char_bigrams(nc)

    for prev in rejected_texts:
        np = _norm_text(prev)
        if not np:
            continue
        if nc == np:
            return True
        if min(len(nc), len(np)) >= 6 and (nc in np or np in nc):
            return True
        pb = _char_bigrams(np)
        inter = len(cb & pb)
        union = len(cb | pb)
        min_len = min(len(cb), len(pb))
        if (union > 0 and (inter / union) >= bigram_jaccard_thresh) or (min_len >= 5 and (inter / min_len) >= 0.65):
            return True
    return False


def _clean_col(val: str, default: str = "无") -> str:
    s = " ".join(str(val or "").splitlines()).replace("|", "｜").strip()
    return s or default


def format_section9_proposal(content: str, evidence: str, rationale: str, risk: str) -> str:
    return (
        f"- [ ] {_clean_col(content, '未命名提案')} | "
        f"{_clean_col(evidence, '待补证据')} | "
        f"{_clean_col(rationale, '待本人确认')} | "
        f"{_clean_col(risk, '可能为偶发样本')}"
    )


def _extract_existing_section9_contents(lines: list[str], s9_idx: int, end_idx: int) -> list[str]:
    existing: list[str] = []
    for ln in lines[s9_idx + 1 : end_idx]:
        m = re.match(r"^-\s*\[\s*\]\s*(.+)$", ln.strip())
        if m:
            existing.append(m.group(1).split("|", 1)[0].strip())
    return existing


def append_section9_proposals(
    profile_text: str,
    proposals: list[dict[str, Any]],
    rejected_texts: list[str] | None = None,
) -> tuple[str, int, int]:
    """Append non-suppressed 4-column proposals into `PROFILE.md §9`, stripping `（暂无）`."""
    if not proposals:
        return profile_text, 0, 0

    lines = profile_text.splitlines()
    s9_idx = next((i for i, ln in enumerate(lines) if re.match(r"^##\s+9\b", ln)), -1)
    if s9_idx == -1:
        end_idx = len(lines)
        existing_s9: list[str] = []
    else:
        end_idx = next(
            (i for i in range(s9_idx + 1, len(lines)) if lines[i].startswith("## ")),
            len(lines),
        )
        existing_s9 = _extract_existing_section9_contents(lines, s9_idx, end_idx)

    blocklist = [*(rejected_texts or []), *existing_s9]
    to_add: list[str] = []
    suppressed = 0

    for item in proposals:
        content = _clean_col(item.get("content"), "")
        if not content or is_proposal_suppressed(content, blocklist):
            suppressed += 1
            continue
        to_add.append(
            format_section9_proposal(
                content=content,
                evidence=str(item.get("evidence") or ""),
                rationale=str(item.get("rationale") or ""),
                risk=str(item.get("risk") or ""),
            )
        )
        blocklist.append(content)

    if not to_add:
        return profile_text, 0, suppressed

    if s9_idx == -1:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("## 9 提案区（待本人裁决）")
        lines.append("")
        lines.extend(to_add)
    else:
        sec_body = [ln for ln in lines[s9_idx + 1 : end_idx] if ln.strip() != "（暂无）"]
        while sec_body and not sec_body[-1].strip():
            sec_body.pop()
        if not sec_body or sec_body[0].strip():
            sec_body.insert(0, "")
        sec_body.extend(to_add)
        lines = lines[: s9_idx + 1] + sec_body + lines[end_idx:]

    return "\n".join(lines).rstrip() + "\n", len(to_add), suppressed


@dataclass
class ProposalItem:
    index: int
    line_no: int
    raw_line: str
    content: str
    evidence: str
    rationale: str
    risk: str
    proposal_id: str = ""
    line_sha256: str = ""


def parse_proposals(profile_text: str) -> list[ProposalItem]:
    if not re.search(r"^##\s+9\b.*$", profile_text, re.MULTILINE):
        return []
    lines = profile_text.splitlines()
    s9_line = next((idx for idx, ln in enumerate(lines) if re.match(r"^##\s+9\b", ln)), 0)

    items: list[ProposalItem] = []
    occurrences: dict[str, int] = {}
    seq = 0
    for idx in range(s9_line + 1, len(lines)):
        ln = lines[idx].strip()
        if ln.startswith("## "):
            break
        m = re.match(r"^-\s*\[\s*\]\s*(.+)$", ln)
        if not m:
            continue
        seq += 1
        digest = hashlib.sha256(ln.encode()).hexdigest()
        occurrences[digest] = count = occurrences.get(digest, 0) + 1
        proposal_id = f"prop-{digest[:24]}" + (f"-{count}" if count > 1 else "")
        parts = [p.strip() for p in m.group(1).split("|")]
        items.append(
            ProposalItem(
                index=seq, proposal_id=proposal_id, line_sha256=digest,
                line_no=idx,
                raw_line=lines[idx],
                content=parts[0] if len(parts) >= 1 else m.group(1).strip(),
                evidence=parts[1] if len(parts) >= 2 else "",
                rationale=parts[2] if len(parts) >= 3 else "",
                risk=parts[3] if len(parts) >= 4 else "",
            )
        )
    return items
