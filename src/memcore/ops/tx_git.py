"""Managed backup policy and recoverable snapshot transactions.

Writers hold VaultWriteLock from preflight through commit. Recovery never
infers approval from a dirty file. Only the explicit retry entry takes its own lock.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from memcore.config import VaultPaths, atomic_write_text, load_config, now_shanghai_str
from memcore.ops import git_sync
from memcore.ops.git_snapshot import head_oid, publish_tree
from memcore.ops.status import set_sync_pending
from memcore.storage.batch import digest, manifest
from memcore.storage.locks import VaultWriteLock


class ConflictError(RuntimeError):
    def __init__(self, code: str = "conflict", detail: str = ""):
        self.code, self.detail = code, detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class GitSyncPolicy:
    is_git_repo: bool
    enabled: bool
    auto_commit: bool
    auto_push: bool


def resolve_git_sync_policy(paths: VaultPaths, cfg: dict | None = None) -> GitSyncPolicy:
    repo = (paths.root / ".git").exists()
    try:
        options = (load_config(paths, strict=True) if cfg is None else cfg).get("git", {})
    except (OSError, ValueError):
        # A broken file must not silently restore default push privileges.
        return GitSyncPolicy(repo, False, False, False)
    if not isinstance(options, dict):
        return GitSyncPolicy(repo, False, False, False)
    enabled = repo and (options.get("enabled") is None or options["enabled"] is True)
    commit = enabled and options.get("auto_commit", True) is True
    return GitSyncPolicy(repo, enabled, commit, commit and options.get("auto_push", True) is True)


def sync_skipped(policy):
    reason = "not_a_git_repo" if not policy.is_git_repo else "git_disabled" if not policy.enabled else "auto_commit_disabled"
    return dict(ok=True, persisted=True, committed=False, pushed=False, skipped_reason=reason, state="skipped")


def pending_file(paths: VaultPaths) -> Path:
    return paths.index_dir / "pending_git_tx.json"


def _save(paths, tx):
    atomic_write_text(pending_file(paths), json.dumps(tx, ensure_ascii=False), mode=0o600)


def _validate(paths, name):
    path = paths.root / name
    if (not git_sync.is_managed_text_path(name) or name.startswith("./") or "\0" in name
            or path.resolve() != path or path.relative_to(paths.root).as_posix() != name):
        raise ValueError("Unsafe managed snapshot path")


def _stage(paths, snapshots, before, message, tx_id=None, *, intent=None):
    if pending_file(paths).exists():
        previous = json.loads(pending_file(paths).read_bytes())
        if tx_id and previous["tx_id"] == tx_id:
            return previous
        raise ConflictError("pending_git_tx")
    entries = []
    for name, text in snapshots.items():
        _validate(paths, name)
        entries.append(dict(path=name, before_sha256=before.get(name), content=text,
                            after_sha256=hashlib.sha256(text.encode()).hexdigest()))
    intent = intent or {}
    tx = dict(tx_id=tx_id or uuid.uuid4().hex, commit_msg=message, created_at=now_shanghai_str(),
              entries=entries, old_head=intent["old_head"] if "old_head" in intent else head_oid(paths.root))
    if intent.get("defer_push"):
        tx["defer_push"] = True
    _save(paths, tx)
    return tx


def batch_intent(paths, writes, message, *, nightly):
    names = [p.relative_to(paths.root).as_posix() for p in writes]
    policy = preflight_managed_write(paths, names, allowed={"state/life_snapshot.json"} if nightly else ())
    if not policy.auto_commit:
        return None, sync_skipped(policy)
    before = {"state/ssot.rev": digest(paths.ssot_rev_file), "state/cursors.json": digest(paths.cursors_snapshot)}
    return dict(message=message, before=before, old_head=head_oid(paths.root), defer_push=nightly), None


def stage_batch(paths, batch, cursor_text):
    """Hand off the four-step journal before unlinking it, including on replay."""
    intent = batch.get("git")
    if not intent:
        return None
    snapshots = {e["name"]: e["text"] for e in batch["entries"]}
    before = {e["name"]: e["before"] for e in batch["entries"]}
    if snapshots:
        snapshots["state/ssot.rev"] = f'{batch["rev"]}\n'
    if cursor_text:
        snapshots["state/cursors.json"] = cursor_text[0]
    if snapshots:
        return _stage(paths, snapshots, {**before, **intent["before"]}, intent["message"], batch["batch_id"], intent=intent)
    return None


def push_pending(paths, *, committed, pending=True):
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_push:
        return dict(ok=True, persisted=True, committed=committed, pushed=False, state="committed_local")
    try:
        result = git_sync._push_checked(paths.root, pending=pending, committed=committed)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result = dict(ok=False, committed=committed, pushed=False, warning=type(exc).__name__)
    set_sync_pending(paths, not result["ok"])
    if not result["ok"]:
        return dict(result, persisted=True, state="persisted_unbacked", retryable=True)
    return dict(result, persisted=True, state="pushed" if result["pushed"] else "up_to_date")


def finish_snapshot_tx(paths, tx, *, push=True):
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_commit:
        return sync_skipped(policy)
    oid = publish_tree(paths, tx, lambda data: _save(paths, data))
    if oid and policy.auto_push and (push or tx.get("defer_push")):
        set_sync_pending(paths, True)
    pending_file(paths).unlink()
    if not oid:
        return dict(ok=True, persisted=True, committed=False, pushed=False,
                    state="nothing_to_commit", skipped_reason="nothing_to_commit")
    result = dict(ok=True, persisted=True, committed=True, pushed=False, state="committed_local")
    if push and policy.auto_push:
        result = push_pending(paths, committed=True)
    return dict(result, commit_oid=oid, staged_paths=[e["path"] for e in tx["entries"]])


def commit_snapshot_tx(paths: VaultPaths, snapshots: dict[str, str], before_digests: dict[str, str | None],
                       commit_msg: str, *, push=True) -> dict:
    for name in snapshots:
        _validate(paths, name)
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_commit:
        return sync_skipped(policy)
    tx = _stage(paths, snapshots, before_digests, commit_msg)
    return finish_snapshot_tx(paths, tx, push=push)


def recover_pending_git_tx(paths: VaultPaths, *, push=True) -> dict:
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_commit:
        return sync_skipped(policy)
    pending = pending_file(paths)
    if not pending.exists():
        return dict(ok=True, committed=False, pushed=False, status="no_pending_tx")
    tx = json.loads(pending.read_bytes())
    conflicts, names = set(), set()
    for e in tx["entries"]:
        name = e["path"]
        _validate(paths, name)
        if name in names or hashlib.sha256(e["content"].encode()).hexdigest() != e["after_sha256"]:
            raise RuntimeError("Invalid pending Git snapshot")
        names.add(name)
        if digest(paths.root / name) != e["after_sha256"]:
            conflicts.add(name)
    conflicts.update(git_sync.check_dirty_managed_tree(paths.root, names))
    if conflicts:
        return dict(ok=False, status="draft_conflict", conflict_paths=sorted(conflicts))
    if git_sync.staged_changes(paths.root) and not (tx.get("commit_oid") and head_oid(paths.root) == tx["commit_oid"]):
        return dict(ok=False, status="staged_changes")
    return finish_snapshot_tx(paths, tx, push=push)


def preflight_managed_write(paths: VaultPaths, target_rel_paths, *, allowed=()):
    policy = resolve_git_sync_policy(paths)
    if not policy.auto_commit:
        return policy
    recovered = recover_pending_git_tx(paths)
    if recovered.get("status") == "draft_conflict":
        raise ConflictError("pending_tx_draft_conflict", ", ".join(recovered["conflict_paths"]))
    if not recovered["ok"] and not recovered.get("persisted"):
        raise ConflictError(recovered["status"])
    for name in target_rel_paths:
        _validate(paths, name)
    if git_sync.staged_changes(paths.root):
        raise ConflictError("staged_changes")
    dirty = git_sync.check_dirty_managed_tree(paths.root, set(allowed))
    if dirty:
        raise ConflictError("dirty_managed_tree", ", ".join(dirty))
    return policy


def retry_pending_git_sync(paths: VaultPaths) -> dict:
    with VaultWriteLock(paths.write_lock_file, timeout=5):
        policy = resolve_git_sync_policy(paths)
        if not policy.auto_commit:
            return sync_skipped(policy)
        recovered = recover_pending_git_tx(paths, push=False)
        if not recovered["ok"] or not policy.auto_push:
            return recovered
        return push_pending(paths, committed=recovered["committed"])


def prepare_write(paths, targets, sync_git, use_daemon, sock_path=None):
    from memcore.storage.crash_protocol import reconcile_crash_state
    if manifest(paths).exists():
        message = "chore(memcore): recover batch" if sync_git and resolve_git_sync_policy(paths).auto_commit else ""
        reconcile_crash_state(paths, use_daemon, sock_path, hold_lock=False, git_message=message)
    if sync_git:
        preflight_managed_write(paths, targets)
