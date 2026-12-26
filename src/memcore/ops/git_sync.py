"""Git dirty-tree guard, text-only vault sync (no force push, no sqlite), and log rotation."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

MANAGED_TEXT_EXACT: frozenset[str] = frozenset(
    {
        "PROFILE.md",
        "working.md",
        "state/cursors.json",
        "state/working.json",
        "state/working_archive.jsonl",
        "state/entities.json",
        "state/memcore.toml",
        "state/life_snapshot.json",
        "state/rejected_proposals.json",
        "state/ssot.rev",
        "state/undo_log.jsonl",
    }
)


def is_managed_text_path(rel_path: str) -> bool:
    norm = rel_path.removeprefix("./")
    if not norm or norm.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal")):
        return False
    if norm in MANAGED_TEXT_EXACT:
        return True
    return (norm.startswith("observations/") and norm.endswith(".md")
            and "\\" not in norm and not set(norm.split("/")) & {"", ".", "..", ".git"})


def rotate_log_file(log_path: Path, max_bytes: int = 2_097_152, backups: int = 3) -> bool:
    """Rotate `log_path` when size >= `max_bytes`, keeping up to `backups` `.1..N` archives."""
    if not log_path.is_file():
        return False
    try:
        if log_path.stat().st_size < int(max_bytes):
            return False
    except OSError:
        return False

    keep = max(1, int(backups))
    oldest = log_path.with_name(f"{log_path.name}.{keep}")
    if oldest.exists():
        try:
            oldest.unlink()
        except OSError:
            pass
    for idx in range(keep - 1, 0, -1):
        src = log_path.with_name(f"{log_path.name}.{idx}")
        dst = log_path.with_name(f"{log_path.name}.{idx + 1}")
        if src.exists():
            os.replace(src, dst)
    os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    try:
        os.chmod(log_path.with_name(f"{log_path.name}.1"), 0o600)
    except OSError:
        pass
    return True


def _run_git(vault_root: Path, args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(vault_root), *args],
        capture_output=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        text=True,
        timeout=timeout,
        check=False,
    )


def _porcelain_paths(vault_root: Path) -> list[str]:
    proc = _run_git(vault_root, ["status", "--porcelain=v1", "--no-renames", "-z", "-uall"])
    if proc.returncode != 0:
        raise RuntimeError("Cannot verify Git worktree")
    return [entry[3:] for entry in proc.stdout.split("\0") if len(entry) > 3]


def check_dirty_managed_tree(
    vault_root: Path,
    allowed_paths: set[str] | None = None,
) -> list[str]:
    """Return managed text paths carrying uncommitted edits outside `allowed_paths`."""
    allow = {p.strip().lstrip("./") for p in (allowed_paths or set()) if p.strip()}
    dirty: list[str] = []
    for p in _porcelain_paths(vault_root):
        if is_managed_text_path(p) and p not in allow:
            dirty.append(p)
    return dirty


def staged_changes(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    staged = _run_git(root, ["diff", "--cached", "--name-only", "-z"])
    return bool(staged.returncode or staged.stdout)


def _push_checked(root: Path, *, pending: bool, committed: bool, retry: bool = True) -> dict[str, Any]:
    """Pin the verified commit and destination. Never push implicit refs or tags."""
    result = {"ok": True, "committed": committed, "pushed": False}

    def fail(reason):
        return {**result, "ok": False, "warning": reason}

    remotes = _run_git(root, ["remote"])
    if remotes.returncode:
        return fail("remote_check_failed")
    if not remotes.stdout.strip():
        return result if committed else {**result, "skipped_reason": "nothing_to_commit"}

    branch = _run_git(root, ["symbolic-ref", "--quiet", "HEAD"])
    if branch.returncode:
        return fail("no_branch")
    fmt = "%(objectname)%00%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)"
    ref = _run_git(root, ["for-each-ref", "--format=" + fmt, branch.stdout.strip()])
    parts = ref.stdout.rstrip("\n").split("\0")
    if ref.returncode or len(parts) != 4:
        return fail("unknown_branch")
    head, upstream, remote, dest = parts
    if not upstream or remote not in remotes.stdout.splitlines() or not dest.startswith("refs/heads/"):
        return fail("no_verified_upstream")

    commits = _run_git(root, ["rev-list", "--parents", f"{upstream}..{head}"])
    if commits.returncode:
        return fail("unknown_upstream")
    if not commits.stdout.strip():
        return {**result, "skipped_reason": "nothing_to_commit"}
    if _porcelain_paths(root):
        return fail("dirty_worktree")
    for line in commits.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            return fail("nonlinear_or_unrelated_history")
        diff = _run_git(root, ["diff-tree", "--no-renames", "--no-commit-id", "--name-only", "-r", "-z", fields[0]])
        names = diff.stdout.rstrip("\0").split("\0")
        if diff.returncode or not all(map(is_managed_text_path, names)):
            return fail("unmanaged_outgoing_commit")

    from memcore.config import VaultPaths
    from memcore.ops.tx_git import resolve_git_sync_policy
    if not resolve_git_sync_policy(VaultPaths.from_dir(root)).auto_push:
        return {**result, "skipped_reason": "auto_push_disabled"}
    sent = _run_git(root, ["push", "--no-follow-tags", "--", remote, f"{head}:{dest}"], timeout=30.0)
    if not sent.returncode:
        return {**result, "pushed": True}
    # Only reconcile a non-fast-forward, never a transport or authentication failure.
    if retry and ("non-fast-forward" in sent.stderr or "fetch first" in sent.stderr) and not _porcelain_paths(root):
        rebased = _run_git(root, ["pull", "--rebase", "--", remote, dest], timeout=30.0)
        if rebased.returncode:
            _run_git(root, ["rebase", "--abort"], timeout=15.0)
            return fail("rebase_failed")
        return _push_checked(root, pending=True, committed=committed, retry=False)
    return fail("push_failed")


def git_sync_vault(
    vault_root: Path,
    allowed_paths: list[str] | None = None,
    commit_msg: str = "chore(memcore): nightly memory sync",
    push: bool = True,
    *, pending: bool = False, snapshots: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Legacy callers approve the current managed edits. Nightly supplies frozen input."""
    from memcore.config import VaultPaths
    from memcore.ops.tx_git import (commit_snapshot_tx, recover_pending_git_tx,
                                    resolve_git_sync_policy, sync_skipped, push_pending)
    paths = VaultPaths.from_dir(vault_root)
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_commit:
        return sync_skipped(policy)
    push = push and policy.auto_push
    recovered = recover_pending_git_tx(paths, push=False)
    if not recovered["ok"]:
        return recovered
    if staged_changes(vault_root):
        return {"ok": False, "committed": False, "pushed": False, "skipped_reason": "staged_changes"}

    allowed = None if allowed_paths is None else {p.removeprefix("./") for p in allowed_paths}
    dirty = check_dirty_managed_tree(vault_root)
    unexpected = [p for p in dirty if allowed is not None and p not in allowed]
    if unexpected:
        return {"ok": False, "committed": False, "pushed": False,
                "skipped_reason": "dirty_managed_tree", "dirty_paths": unexpected}
    if snapshots is None:
        snapshots = {}
        for name in dirty:
            path = paths.root / name
            if path.resolve() != path or not path.is_file():
                return {"ok": False, "committed": False, "pushed": False, "error": "unsafe_or_missing_path"}
            snapshots[name] = path.read_bytes().decode()
    if allowed is not None and not snapshots.keys() <= allowed:
        raise ValueError("Unapproved snapshot paths")
    if snapshots:
        return commit_snapshot_tx(paths, snapshots, {}, commit_msg, push=push)
    if push:
        return push_pending(paths, committed=recovered.get("committed", False), pending=pending)
    if not recovered["committed"]:
        recovered.update(skipped_reason="nothing_to_commit")
    return recovered
