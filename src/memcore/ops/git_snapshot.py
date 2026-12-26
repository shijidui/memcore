"""Build and verify a Git tree without reading files or staging the user's edits."""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from memcore.ops.git_sync import is_managed_text_path, staged_changes


def _git(root, *args, data=None, index=None):
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    proc = subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True,
                          env=env, timeout=20, check=False)
    if proc.returncode:
        raise RuntimeError(f"Git snapshot failed: {args[0]}")
    return proc.stdout


def head_oid(root):
    # A missing branch has no parent. Do not mistake other Git failures for it.
    result = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", "HEAD"],
                            capture_output=True, timeout=20)
    if result.returncode == 1:
        _git(root, "symbolic-ref", "HEAD")
        return None
    if result.returncode:
        raise RuntimeError("Cannot verify HEAD")
    return result.stdout.decode().strip()


def _verify(root, oid, parent, entries):
    parents = _git(root, "rev-list", "--parents", "-1", oid).decode().split()
    if parents != ([oid, parent] if parent else [oid]):
        raise RuntimeError("Unexpected commit parents")
    names = _git(root, "diff-tree", "--no-renames", "--root", "--no-commit-id",
                 "--name-only", "-r", "-z", oid).decode().split("\0")
    changed = set(filter(None, names))
    if not changed <= entries.keys() or not all(map(is_managed_text_path, changed)):
        raise RuntimeError("Unexpected commit paths")
    for name, entry in entries.items():
        blob = _git(root, "cat-file", "blob", f"{oid}:{name}")
        if hashlib.sha256(blob).hexdigest() != entry["after_sha256"]:
            raise RuntimeError("Unexpected commit bytes")


def _update(root, blobs, index=None):
    # A single index lock covers all entries, even for a multi-file batch.
    args = ["update-index", "--add"]
    for name, blob in blobs.items():
        args.extend(["--cacheinfo", f"100644,{blob},{name}"])
    _git(root, *args, index=index)


def _build(paths, parent, blobs, message):
    root = paths.root
    with tempfile.TemporaryDirectory(dir=paths.index_dir, prefix="git-tx-") as tmp:
        index = Path(tmp) / "index"
        if parent:
            _git(root, "read-tree", parent, index=index)
        _update(root, blobs, index=index)
        tree = _git(root, "write-tree", index=index).decode().strip()
    if parent and tree == _git(root, "rev-parse", parent + "^{tree}").decode().strip():
        return None
    parents = ["-p", parent] if parent else []
    return _git(root, "commit-tree", tree, *parents, "-m", message).decode().strip()


def _repair_index(root, parent, entries, blobs):
    """After an interrupted ref move, only replace entries left at the old tree."""
    names = set(filter(None, _git(root, "diff", "--cached", "--no-renames",
                                  "--name-only", "-z").decode().split("\0")))
    if not names <= entries.keys():
        raise RuntimeError("staged_changes")
    for name in names:
        if parent:
            _git(root, "--literal-pathspecs", "diff", "--cached", "--quiet", parent, "--", name)
        elif _git(root, "--literal-pathspecs", "ls-files", "--stage", "--", name):
            raise RuntimeError("staged_changes")
    if names:
        _update(root, {name: blobs[name] for name in names})


def publish_tree(paths, tx, save):
    root = paths.root
    entries = {e["path"]: e for e in tx["entries"]}
    blobs = {name: _git(root, "hash-object", "-w", "--stdin", data=e["content"].encode()).decode().strip()
             for name, e in entries.items()}
    current = head_oid(root)
    parent = tx.get("old_head", current)
    oid = tx.get("commit_oid")
    if oid and current == oid:
        _verify(root, oid, parent, entries)
        _repair_index(root, parent, entries, blobs)
        return oid
    if current != parent:
        raise RuntimeError("HEAD changed during transaction")
    if staged_changes(root):
        raise RuntimeError("staged_changes")
    oid = _build(paths, parent, blobs, tx["commit_msg"])
    if not oid:
        return None
    _verify(root, oid, parent, entries)
    if staged_changes(root):
        raise RuntimeError("staged_changes")
    tx.update(old_head=parent, commit_oid=oid)
    save(tx)
    _git(root, "update-ref", "HEAD", oid, parent or "0" * len(oid))
    _repair_index(root, parent, entries, blobs)
    return oid
