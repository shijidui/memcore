"""Bi-temporal Markdown observation parser supporting both V4 mem: tags and legacy formats."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from memcore.retrieval.tokenizer import (
    MEM_COMMENT_RE,
    STATUS_COMMENT_RE,
    strip_provenance_comments,
)

from memcore.storage.chunk_text import compose_searchable_text, render_chunk_display

NUMBERED_ENTRY = re.compile(r"^\d+\.\s+")
BOLD_TITLE_RE = re.compile(r"^\*\*([^*]+)\*\*\s*")
DATE_IN_TEXT_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
MEM_KV_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^\s]+))')


# Exactly the observation fields persisted by index_sync (no vectors or scores).
SOURCE_FIELDS = (
    "mem_id", "doc_path", "doc_date", "section", "memory_type", "status",
    "title", "fact", "inference", "content_hash", "source_span", "entity_ids",
    "superseded_by", "valid_from", "valid_until", "retracted_at",
)


@dataclass
class ObservationChunk:
    chunk_id: str
    doc_path: str
    doc_date: str
    section: str
    text: str
    content_hash: str
    source_keys: str = ""
    memory_type: str = "legacy_untyped"
    status: str = "active"
    title: str = ""
    fact: str = ""
    inference: str = ""
    entity_ids: str = ""
    superseded_by: str = ""
    valid_from: str = ""
    valid_until: str = ""
    retracted_at: str = ""

    @property
    def mem_id(self) -> str:
        return self.chunk_id

    @property
    def source_span(self) -> str:
        return self.source_keys

    @property
    def searchable_text(self) -> str:
        return compose_searchable_text(self.title, self.fact)


def split_title_fact_inference(clean_text: str) -> tuple[str, str, str]:
    """Split clean observation text into `(title, pure_fact, inference)`."""
    rest = (clean_text or "").strip()
    title = ""
    m_title = BOLD_TITLE_RE.match(rest)
    if m_title:
        title = m_title.group(1).strip()
        rest = rest[m_title.end() :].strip()

    inference = ""
    if "→" in rest:
        idx = rest.rfind("→")
        inference = rest[idx:].strip()
        pure_fact = rest[:idx].strip()
    else:
        pure_fact = rest

    return title, pure_fact, inference


def single_line(value):
    lines = [re.sub(r"^\s*(?:[-*+] |\d+[.)] )", "", s) for s in value.splitlines()]
    return " ".join(" ".join(lines).split()).replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def checked_append(original, updated, day, mid):
    def ids(text):
        return [c.mem_id for c in parse_observation_text(text, day, day, True)]
    before = ids(original)
    after = ids(updated)
    if after.count(mid) != 1 or [item for item in after if item != mid] != before:
        raise ValueError("Observation round-trip changed record boundaries")
    return updated


def safe_reason(value: str, limit: int) -> str:
    import html
    return html.escape(" ".join(value.split())[:limit], quote=True).replace("-", "&#45;")


def parse_inline_metadata(raw_text: str, doc_date: str) -> dict[str, str]:
    """Extract V4 `<!-- mem:... -->` and legacy status comments from a raw observation entry."""
    meta: dict[str, str] = {
        "mem_id": "",
        "memory_type": "legacy_untyped",
        "status": "active",
        "entity_ids": "",
        "superseded_by": "",
        "valid_from": doc_date,
        "valid_until": "",
        "retracted_at": "",
    }

    for m in MEM_COMMENT_RE.finditer(raw_text):
        body = m.group(1)
        kv = {k: (v1 or v2) for k, v1, v2 in MEM_KV_RE.findall(body)}
        if kv.get("id"):
            meta["mem_id"] = kv["id"].strip()
        if kv.get("type"):
            meta["memory_type"] = kv["type"].strip()
        if kv.get("ent"):
            meta["entity_ids"] = kv["ent"].strip()
        if kv.get("status"):
            st = kv["status"].strip().lower()
            if st in ("active", "superseded", "retracted", "expired"):
                meta["status"] = st
        if kv.get("by"):
            meta["superseded_by"] = kv["by"].strip()
        if kv.get("at"):
            at_val = kv["at"].strip()
            if meta["status"] == "retracted":
                meta["retracted_at"] = at_val
            else:
                meta["valid_until"] = at_val

    for m in STATUS_COMMENT_RE.finditer(raw_text):
        st = m.group(1).strip().lower()
        # A soft retraction preserves the original line, including old status notes.
        if meta["status"] == "retracted" and st != "retracted":
            continue
        note = m.group(2).strip()
        meta["status"] = st
        dm = DATE_IN_TEXT_RE.search(note)
        if dm:
            if st == "retracted":
                meta["retracted_at"] = meta["retracted_at"] or dm.group(1)
            else:
                meta["valid_until"] = meta["valid_until"] or dm.group(1)

    if meta["status"] == "active" and re.search(r"\bsuperseded\s+by=", raw_text, re.I):
        meta["status"] = "superseded"
        m_by = re.search(r"\bsuperseded\s+by=([^\s>]+)", raw_text, re.I)
        if m_by:
            meta["superseded_by"] = m_by.group(1).strip()

    return meta


def parse_observation_file(
    path: Path,
    profile_dir: Path | None = None,
    include_inactive: bool = False,
    *, wanted_ids=None,
) -> list[ObservationChunk]:
    """Parse an `observations/YYYY-MM-DD.md` file into structured bi-temporal chunks."""
    _ = profile_dir
    rel_path = f"observations/{path.name}"
    m_date = re.match(r"^(\d{4}-\d{2}-\d{2})\.md$", path.name)
    doc_date = m_date.group(1) if m_date else path.stem
    text = path.read_text(encoding="utf-8", errors="replace")
    return parse_observation_text(text, rel_path, doc_date, include_inactive, wanted_ids=wanted_ids)


def _unambiguous_active(raw_text: str) -> bool:
    """Import is tolerant. Automatic recall must reject damaged or conflicting metadata."""
    seen = set()
    for tag in MEM_COMMENT_RE.finditer(raw_text):
        body = tag.group(1)
        end = 0
        for match in MEM_KV_RE.finditer(body):
            key, quoted, plain = match.groups()
            key = key.lower()
            if key in seen or body[end:match.start()].strip() or (end and end == match.start()):
                return False
            if key == "status" and (quoted or plain or "").strip().lower() != "active":
                return False
            end = match.end()
            seen.add(key)
        if body[end:].strip():
            return False
    return True


def observation_entries(text):
    """Yield the zero-based first line, section and contiguous entry lines before metadata parsing."""
    section, start, buf = "", 0, []
    for i, line in enumerate(text.splitlines()):
        stripped = line.strip()
        heading = stripped.startswith("## ")
        number = NUMBERED_ENTRY.match(stripped) if section == "样本" else None
        bullet = section == "观察中" and stripped.startswith("- ")
        if heading or not stripped or number or bullet:
            if buf:
                yield start, section, buf
            buf = []
            if heading:
                section = "样本" if "今日样本" in stripped else "观察中" if "观察中" in stripped else ""
            elif number or bullet:
                start = i
                buf = [stripped[number.end():] if number else stripped[2:].strip()]
        elif buf:
            buf.append(stripped)
    if buf:
        yield start, section, buf


def parse_observation_text(text, rel_path, doc_date, include_inactive=False, *, wanted_ids=None, strict=False):
    # Explicit IDs must occur literally in the joined entry. Generated IDs
    # contain "#" and require hashing every entry to preserve occurrence counts.
    # Joining stripped lines inserts a space, so a whitespace-free literal
    # must already occur in the decoded text. Never consume one-shot inputs.
    if not strict and type(wanted_ids) in (set, frozenset) and 0 < len(wanted_ids) <= 10:
        if (all(type(mid) is str and mid and "#" not in mid and not re.search(r"\s", mid)
                for mid in wanted_ids) and not any(mid in text for mid in wanted_ids)):
            return []
    wanted = None
    if wanted_ids and all("#" not in mid for mid in wanted_ids):
        ids = "|".join(map(re.escape, wanted_ids))
        # Avoid fully parsing e.g. row10..row19999 when a Hook wants row1.
        wanted = re.compile(rf'(?:{ids})(?=\s|"|-->|$)' if strict else ids)

    chunks: list[ObservationChunk] = []
    seen_hashes: dict[str, int] = {}

    def flush(current_kind, current_buf) -> None:
        raw_text = current_buf[0] if len(current_buf) == 1 else " ".join(current_buf)
        raw_text = raw_text.strip()
        if wanted and not wanted.search(raw_text):
            return
        if not raw_text:
            return

        meta = parse_inline_metadata(raw_text, doc_date)
        if strict and meta["status"] == "active" and not _unambiguous_active(raw_text):
            meta["status"] = "invalid"
        if not include_inactive and meta["status"] != "active":
            return

        clean_text, src_keys = strip_provenance_comments(raw_text)
        if not clean_text and not (strict and meta["mem_id"]):
            return

        title, pure_fact, inference = split_title_fact_inference(clean_text)
        display_text = render_chunk_display(title, pure_fact, inference)
        h = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()
        if meta["mem_id"]:
            chunk_id = meta["mem_id"]
        else:
            short_h = h[:12]
            occ = seen_hashes.get(short_h, 0) + 1
            seen_hashes[short_h] = occ
            chunk_id = f"{rel_path}#{short_h}" if occ == 1 else f"{rel_path}#{short_h}-{occ}"

        chunks.append(
            ObservationChunk(
                chunk_id=chunk_id,
                doc_path=rel_path,
                doc_date=doc_date,
                section=current_kind,
                text=display_text,
                content_hash=h,
                source_keys=src_keys,
                memory_type=meta["memory_type"],
                status=meta["status"],
                title=title,
                fact=pure_fact,
                inference=inference,
                entity_ids=meta["entity_ids"],
                superseded_by=meta["superseded_by"],
                valid_from=meta["valid_from"],
                valid_until=meta["valid_until"],
                retracted_at=meta["retracted_at"],
            )
        )

    for _, current_kind, current_buf in observation_entries(text):
        flush(current_kind, current_buf)
    return chunks


def unique_observations(paths, writes=None, *, strict=False):
    """Read the proposed Markdown set, including tombstones, before publishing it."""
    writes = writes or {}
    files = set(paths.observations_dir.glob("*.md"))
    files.update(p for p in writes if p.parent == paths.observations_dir and p.suffix == ".md")
    seen = {}
    for path in sorted(files):
        if strict:
            if path.resolve(strict=True) != path or not path.is_file():
                raise OSError("Unsafe observation path")
            rows = parse_observation_text(path.read_text(encoding="utf-8"), f"observations/{path.name}",
                                          path.stem, True, strict=True)
        elif path in writes:
            rows = parse_observation_text(writes[path], f"observations/{path.name}", path.stem, True)
        else:
            rows = parse_observation_file(path, paths.root, include_inactive=True)
        for row in rows:
            if row.mem_id in seen:
                identifier = "" if strict else " " + row.mem_id
                raise ValueError(f"Duplicate mem_id{identifier} in {seen[row.mem_id]} and {path.name}")
            seen[row.mem_id] = path.name
            yield row
