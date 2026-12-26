"""Reviewable entity-only edits for existing observations. No working-state bootstrap."""
from __future__ import annotations

import hashlib
import json
import re

from memcore.state.entities import EntityRegistry
from memcore.storage.batch import target
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.locks import FileDriftError, FileSnapshotGuard
from memcore.storage.obs_parser import MEM_KV_RE, parse_observation_text

_COMMENT = re.compile(r"<!--\s*mem:(.*?)-->", re.I)


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RetagSnapshotGuard(FileSnapshotGuard):
    """Bind approval to inputs, scope policy, and the exact strings handed to prepare()."""

    def __init__(self, paths, include_expansions, approved):
        self.paths = paths
        self.registry = paths.state_dir / "entities.json"
        self.undo = paths.state_dir / "undo_log.jsonl"
        self.include_expansions = include_expansions
        self.approved = approved
        self.names = self._names()
        super().__init__([self.registry, self.undo], observations=paths.observations_dir)

    @property
    def members(self):
        return frozenset(self._members)

    def _names(self):
        folder = self.paths.observations_dir
        if folder.is_symlink():
            raise ValueError("Invalid observations directory")
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def drifted_paths(self):
        drift = super().drifted_paths()
        if self.names != self._names():
            drift.append(self.paths.observations_dir)
        return drift

    def _observation_paths(self):
        members = super()._observation_paths()
        if any(p.resolve() != p for p in (*members, self.registry, self.undo)):
            raise ValueError("Retag inputs must not be symlinks")
        return members

    def read(self, path):
        snap = self._snapshots[path]
        data = path.read_bytes() if snap.exists else b""
        if snap.exists and hashlib.sha256(data).hexdigest() != snap.sha256:
            raise FileDriftError([path])
        return data.decode("utf-8")

    def plan_digest(self, writes):
        payload = {
            "format": 1, "include_expansions": self.include_expansions, "members": self.names,
            "inputs": {p.relative_to(self.paths.root).as_posix(): s.sha256 if s.exists else None
                       for p, s in self.snapshots.items()},
            "writes": {p.relative_to(self.paths.root).as_posix(): _sha(text) for p, text in writes.items()},
        }
        return _sha(json.dumps(payload, sort_keys=True, separators=(",", ":")))

    def assert_clean(self, writes=None):
        super().assert_clean()
        if self.plan_digest(writes or {}) != self.approved:
            raise ValueError("plan_digest mismatch: preview again before applying")


def _protected(guard):
    protected = set()
    for line in guard.read(guard.undo).splitlines():
        if line.strip():
            item = json.loads(line)
            if item.get("undone") is not True:
                protected.add(item["mem_id"])
    return protected


def _fields(comment):
    fields = {}
    for m in MEM_KV_RE.finditer(comment.group(1)):
        key = m[1]
        if key in ("id", "ent") and key in fields:
            raise ValueError("Ambiguous observation metadata")
        fields[key] = m
    return fields


def _replace(comment, field, ids):
    original = comment.group()
    value = ",".join(ids)
    if not field:
        pos = len(original[:-3].rstrip())
        return original[:pos] + " ent=" + value + original[pos:]
    start, end = field.span(2 if field[2] is not None else 3)
    offset = comment.start(1) - comment.start()
    return original[:offset + start] + value + original[offset + end:]


def _changes(guard, registry, protected):
    fills, expansions, diff = [], [], []
    writes, seen = {}, set()
    skipped = 0
    for path in sorted(guard.members):
        rel = path.relative_to(guard.paths.root).as_posix()
        text = guard.read(path)
        chunks = {}
        for chunk in parse_observation_text(text, rel, path.stem, True):
            if chunk.mem_id in seen:
                raise ValueError(f"Duplicate memory id in {rel}")
            seen.add(chunk.mem_id)
            chunks[chunk.mem_id] = chunk
        lines = text.splitlines(keepends=True)
        changed = False
        for i, line in enumerate(lines):
            matches = list(_COMMENT.finditer(line))
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError(f"Ambiguous memory comments in {rel} line {i+1}")
            comment = matches[0]
            fields = _fields(comment)
            if "id" not in fields:
                continue
            mid = (fields["id"][2] or fields["id"][3]).strip()
            if mid in protected:
                skipped += 1
                continue
            chunk = chunks.get(mid)
            if not chunk:
                continue
            old = [e.strip() for e in chunk.entity_ids.split(",") if e.strip()]
            evidence = registry.match_evidence(chunk.searchable_text)
            new = list(dict.fromkeys(old + [hit["entity_id"] for hit in evidence]))
            if not set(new).difference(old):
                continue
            row = dict(mem_id=mid, path=rel, line=i+1, old_entities=old, new_entities=new, evidence=evidence)
            (expansions if old else fills).append(row)
            if old and not guard.include_expansions:
                continue
            after = _replace(comment, fields.get("ent"), new)
            updated = line[:comment.start()] + after + line[comment.end():]
            diff.append(dict(row, old_comment=comment.group(), new_comment=after,
                             line_sha256=_sha(updated.rstrip("\r\n"))))
            lines[i] = updated
            changed = True
        if changed:
            writes[path] = "".join(lines)
    return writes, dict(empty_fills=fills, scope_expansions=expansions,
                        skipped_undo_protected=skipped, retag_diff=diff)


def retag_entities(paths, *, apply=False, plan_digest=None, include_expansions=False,
                   use_daemon=True, fault_injector=None):
    if apply and not plan_digest:
        raise ValueError("--apply requires --plan-digest")
    guard = RetagSnapshotGuard(paths, include_expansions, plan_digest)
    registry = EntityRegistry.from_dict(json.loads(guard.read(guard.registry)))
    writes, result = _changes(guard, registry, _protected(guard))
    result.update(ok=True, dry_run=not apply, include_expansions=include_expansions,
                  plan_digest=guard.plan_digest(writes), files_changed=len(writes))
    if apply:
        # Reject an unapproved plan before even initializing a missing index. The
        # authoritative check repeats under the commit lock after crash recovery.
        if result["plan_digest"] != plan_digest:
            raise ValueError("plan_digest mismatch: preview again before applying")
        committer = FourStepCommitter(paths, use_daemon=use_daemon, fault_injector=fault_injector)
        result["commit"] = committer.commit(ssot_writes=writes, snapshot_guard=guard)
    else:
        # Preview never locks, initializes databases or replays a pending batch.
        drift = guard.drifted_paths()
        if drift:
            raise FileDriftError(drift)
    return result


def rollback_retag(paths, retag_diff, *, use_daemon=True):
    """Reverse only unchanged tagged lines. Reject drift, new undo protection and ambiguous matches."""
    guard = RetagSnapshotGuard(paths, False, None)
    protected = _protected(guard)
    writes = {}
    for row in retag_diff:
        path = target(paths, row["path"])
        if path not in guard.members or row["mem_id"] in protected:
            raise ValueError("Missing or protected observation")
        text = writes[path] if path in writes else guard.read(path)
        lines = text.splitlines(keepends=True)
        old, new = row["old_comment"], row["new_comment"]
        before = _COMMENT.fullmatch(old)
        fields = _fields(before) if before else {}
        if ("id" not in fields or (fields["id"][2] or fields["id"][3]) != row["mem_id"]
                or _replace(before, fields.get("ent"), row["new_entities"]) != new):
            raise ValueError("Invalid comment diff")
        matches = [i for i, line in enumerate(lines) if new in line and _sha(line.rstrip("\r\n")) == row["line_sha256"]]
        if len(matches) != 1:
            raise FileDriftError([path])
        i = matches[0]
        lines[i] = lines[i].replace(new, old, 1)
        writes[path] = "".join(lines)
    guard.approved = guard.plan_digest(writes)
    return FourStepCommitter(paths, use_daemon=use_daemon).commit(ssot_writes=writes, snapshot_guard=guard)
