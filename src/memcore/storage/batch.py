"""Roll forward interrupted text writes under VaultWriteLock before any span scan."""
import hashlib
import json
from pathlib import Path

from memcore.config import VaultPaths, atomic_write_text


def manifest(paths: VaultPaths) -> Path:
    return paths.index_dir / "pending_batch.json"


def digest(path: Path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def target(paths, name):
    p = paths.root / name
    if (not p.is_relative_to(paths.root) or p.resolve() != p or Path(name).is_absolute()
            or p.parent not in (paths.root, paths.state_dir, paths.observations_dir)
            or p.suffix not in {".md", ".json", ".jsonl", ".rev"}):
        raise ValueError("Unsafe batch path")
    return p


def prepare(paths, writes, rev, *, runtime=None, git=None, guard=None):
    entries = []
    for p, content in writes.items():
        name = p.relative_to(paths.root).as_posix()
        before = digest(target(paths, name))
        after = hashlib.sha256(content.encode()).hexdigest()
        if before != after:
            entries.append(dict(name=name, before=before, after=after, text=content))
    # Verify after reading "before" hashes. A late edit must not become the
    # accepted baseline between the snapshot check and journal preparation.
    if guard is not None:
        guard.assert_clean(writes)
    if not entries and not runtime:
        return None
    if not entries:
        rev -= 1
    import uuid

    batch = dict(batch_id=uuid.uuid4().hex, rev=rev, entries=entries, state="preparing")
    if git:
        batch["git"] = git
    if runtime:
        batch["runtime"] = runtime
    atomic_write_text(manifest(paths), json.dumps(batch, ensure_ascii=False))
    return batch


def replay(paths, batch, current_rev, inject=None):
    rev = batch["rev"]
    if current_rev not in (rev - 1, rev):
        raise RuntimeError("Unexpected revision during recovery")
    changed = []
    for i, entry in enumerate(batch["entries"]):
        p = target(paths, entry["name"])
        if hashlib.sha256(entry["text"].encode()).hexdigest() != entry["after"]:
            raise RuntimeError("Batch content checksum mismatch")
        if digest(p) not in (entry["before"], entry["after"]):
            raise RuntimeError(f"Batch recovery conflict: {p.name}")
        changed.append(entry["name"])
    for i, entry in enumerate(batch["entries"]):
        p = target(paths, entry["name"])
        actual = digest(p)
        if actual != entry["after"]:
            if actual != entry["before"]:
                raise RuntimeError(f"Concurrent edit: {p.name}")
            atomic_write_text(p, entry["text"])
        if inject:
            inject(f"after_ssot_file_{i}")
    if current_rev != rev:
        atomic_write_text(paths.ssot_rev_file, f"{rev}\n")
    batch["state"] = "files_written"
    atomic_write_text(manifest(paths), json.dumps(batch, ensure_ascii=False))
    return changed + ["state/ssot.rev"] if changed else []
