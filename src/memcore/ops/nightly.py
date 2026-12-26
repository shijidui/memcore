"""V4 nightly & 3600s wake-up orchestrator with 2s offline backoff, log rotation & atomic commit."""

from __future__ import annotations

from memcore.timeutil import vault_clock

from collections import Counter
from contextlib import closing
import argparse
from memcore.platform.locks import acquire_single_instance_lock, release_lock
import json
import os
import subprocess
import sqlite3
import time
from datetime import datetime
from memcore.ops.schedule import should_run_hourly_check
from memcore.storage.batch import manifest
from memcore.storage.runtime_schema import prune_old_logs
from memcore.storage.crash_protocol import reconcile_crash_state
from pathlib import Path
from typing import Any

from memcore.collectors.agy_claude import scan_antigravity, scan_claude
from memcore.collectors.codex_dsh import scan_codex, scan_dsh
from memcore.collectors.gemini import scan_gemini_takeout
from memcore.collectors.models import SessionBatch, _pack_batches
from memcore.config import VaultPaths
from memcore.ops.status import Outcome, health, record, sync_pending
from memcore.ops.ingest_policy import DEFAULT_API_BASE, resolve_policies
from memcore.ops.ingest_queue import _batch_cursor_dict, _load_cursors_ro, process_queue
from memcore.ops.git_sync import check_dirty_managed_tree, git_sync_vault, rotate_log_file, staged_changes
from memcore.ops.tx_git import (
    pending_file, recover_pending_git_tx, resolve_git_sync_policy, retry_pending_git_sync, sync_skipped,
)
from memcore.storage.locks import VaultWriteLock
from memcore.ops.permissions import enforce_vault_permissions
from memcore.providers.llm import LLMProvider, OpenAICompatibleProvider, probe_endpoint_reachable
from memcore.state.entities import EntityRegistry
from memcore.storage.crash_protocol import FourStepCommitter


def _llm_missing():
    return {"ok": False, "status": "llm_not_configured", "reason": "LLM disabled or endpoint/model missing",
            "cursors_advanced": 0}


def _sync(paths, allowed, message, snapshots=None, committed=False):
    policy = resolve_git_sync_policy(paths)
    if policy.is_git_repo and not policy.auto_commit:
        return sync_skipped(policy)
    try:
        with VaultWriteLock(paths.write_lock_file, timeout=5):
            result = git_sync_vault(paths.root, allowed_paths=sorted(allowed), commit_msg=message,
                                    pending=sync_pending(paths), push=policy.auto_push, snapshots=snapshots)
        if committed:
            result["committed"] = True
            if not policy.auto_push and result["ok"]:
                result.update(state="committed_local", persisted=True)
            result.pop("skipped_reason", None)
        if policy.auto_commit and not policy.auto_push and result["ok"] and not committed:
            result["skipped_reason"] = "auto_push_disabled"
        return result
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def _finish(paths, status, summary, git_res):
    orig_pass = health(status) == "PASS"
    status = record(paths, status, summary, git_res)
    if orig_pass:
        from memcore.storage.runtime_db import open_runtime_db
        try:
            with closing(open_runtime_db(paths.runtime_db, timeout=0.5, busy_ms=500)) as conn:
                prune_old_logs(conn)
        except sqlite3.Error:
            pass
    return status


@vault_clock
def run_nightly(
    vault_dir: Path | str | None = None,
    *,
    dry_run: bool = False,
    since_days: int = 7,
    max_chars: int = 24_000,
    max_batches: int = 3,
    daily_token_limit: int = 200_000,
    sources: str = "agy,dsh,claude,codex",
    gemini_path: str = "",
    sample_run: bool = False,
    backfill: bool = False,
    no_commit: bool = False,
    model: str = "",
    base_url: str = "",
    hourly_check: bool = False,
    force: bool = False,
    log_file: Path | None = None,
    use_daemon: bool = True,
    verbose: bool = False,
    provider: LLMProvider | None = None,
    source_overrides: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
    start_after_override: float | None = None,
    ignore_ingest_disabled: bool = False,
    source_boundaries_override: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Execute V4 nightly extraction with 3600s wake-up guard, 2s offline backoff & atomic commit."""
    paths = VaultPaths.from_dir(vault_dir)
    ingest, llm = resolve_policies(paths)
    preview = dry_run or sample_run
    disabled = not ingest.valid or (not ignore_ingest_disabled and (not ingest.enabled or ingest.sources == ()))
    policy = resolve_git_sync_policy(paths)
    git_active = policy.auto_commit and not no_commit
    if disabled:
        result = dict(ok=True, status="ingest_disabled", scanned_sessions=0, substantive_sessions=0, packed_batches=0)
        if not preview and ingest.valid and git_active and (
            pending_file(paths).exists() or (policy.auto_push and sync_pending(paths))
        ):
            retry = retry_pending_git_sync(paths)
            if not retry["ok"]:
                return dict(result, ok=False, status=retry.get("status", Outcome.SYNC), git=retry)
            result["git"] = retry
        return result
    if log_file is not None and not preview:
        rotate_log_file(log_file)
        if log_file.is_file():
            try:
                os.chmod(log_file, 0o600)
            except OSError:
                pass

    if hourly_check and not force and not preview:
        due, why = should_run_hourly_check(paths, now_dt=now_dt)
        retry_only = not due and git_active and (pending_file(paths).exists() or (policy.auto_push and sync_pending(paths)))
        if not due and not retry_only:
            return {"ok": True, "status": "hourly_skip", "reason": why}
        if retry_only:
            sources = ""

    limits = ingest.boundaries(sources, ignore_ingest_disabled=ignore_ingest_disabled,
                               start_after_override=start_after_override,
                               source_boundaries_override=source_boundaries_override)
    if limits and provider is None and not preview:
        if ignore_ingest_disabled and llm.legacy_fallback:
            return _llm_missing()
        if not llm.legacy_fallback and not llm.provider_options(base_url, model):
            return _llm_missing()

    lock_fd: int | None = None
    if not preview:
        lock_fd = acquire_single_instance_lock(paths.index_dir / "extract_nightly.lock")
        if lock_fd is None:
            return {"ok": True, "status": "lock_busy", "reason": "another_instance_running"}

    try:
        allowed = {"state/life_snapshot.json"}
        snapshots, committed = {}, False
        tag = "backfill" if backfill else "nightly"
        message = f"chore(memcore): {tag} sync" if git_active else ""
        if not preview:
            with VaultWriteLock(paths.write_lock_file, timeout=5):
                if manifest(paths).exists():
                    reconcile_crash_state(paths, use_daemon, hold_lock=False, git_message=message)
                if git_active:
                    recovered = recover_pending_git_tx(paths, push=False)
                    if not recovered["ok"]:
                        record(paths, Outcome.DIRTY, recovered["status"])
                        return recovered
                    committed = recovered["committed"]
                    dirty = check_dirty_managed_tree(paths.root)
                    if hourly_check and not force and set(dirty) - allowed:
                        record(paths, Outcome.DIRTY, "dirty_managed_tree")
                        return {"ok": False, "status": "hourly_skip", "reason": "dirty_managed_tree"}
                    for name in allowed.intersection(dirty):
                        path = paths.root / name
                        if path.is_file() and path.resolve() == path:
                            snapshots[name] = path.read_bytes().decode()
        cursors = _load_cursors_ro(paths, preview=preview)
        since_ts = time.time() - max(0, int(since_days)) * 86400.0 if since_days > 0 else 0.0
        ov = source_overrides or {}
        collected: list[SessionBatch] = []
        for name, scan, keys in (
            ("agy", scan_antigravity, ("agy_glob",)),
            ("dsh", scan_dsh, ("dsh_sessions_dir",)),
            ("claude", scan_claude, ("claude_glob",)),
            ("codex", scan_codex, ("codex_glob", "imports_path")),
        ):
            if name in limits:
                collected.extend(scan(since_ts, cursors, verbose=verbose, start_after_ts=limits[name],
                                      **{key: ov.get(key) for key in keys}))
        if "gemini" in limits:
            collected.extend(scan_gemini_takeout(gemini_path, since_ts, cursors, verbose=verbose,
                                                 start_after_ts=limits["gemini"]))

        substantive = sorted([b for b in collected if b.substantive], key=lambda x: x.mtime, reverse=True)
        non_sub = [b for b in collected if not b.substantive]
        skipped = Counter(b.skip_reason for b in non_sub)
        packed_batches, deferred = _pack_batches(substantive, max_chars=max_chars, max_batches=max_batches)

        if preview:
            from memcore.providers.llm import estimate_prompt_tokens
            texts = ["\n".join(b.formatted_text for b in group) for group in packed_batches]
            return {
                "estimated_chars": sum(map(len, texts)),
                "estimated_tokens": sum(estimate_prompt_tokens([dict(role="user", content=t)]) for t in texts),
                "ok": True, "status": "dry_run" if dry_run else "sample_run", "vault": str(paths.root),
                "dirty_managed_paths": check_dirty_managed_tree(paths.root) if policy.is_git_repo else [],
                "pending_git_tx": pending_file(paths).is_file(),
                "skipped": dict(skipped),
                "scanned_sessions": len(collected), "substantive_sessions": len(substantive),
                "packed_batches": len(packed_batches), "deferred_sessions": len(deferred),
            }

        if collected and resolve_policies(paths) != (ingest, llm):
            return {"ok": False, "status": "authorization_changed", "cursors_advanced": 0}
        pre_dirty = check_dirty_managed_tree(paths.root, allowed) if policy.auto_commit else []
        if pre_dirty:
            # An empty scan still emits the scheduler's noop heartbeat. Never
            # modify text, index, cursors or Git with a user draft present.
            status = Outcome.DIRTY if collected else Outcome.NOOP
            record(paths, status, "dirty_managed_tree")
            return {"ok": False, "status": status, "reason": "dirty_managed_tree", "dirty_paths": pre_dirty}
        if git_active and staged_changes(paths.root):
            record(paths, Outcome.SYNC, "staged_changes")
            return {"ok": False, "status": Outcome.SYNC, "reason": "staged_changes"}
        def commit_cursors():
            result = FourStepCommitter(paths, use_daemon=use_daemon).commit(
                cursor_updates=[_batch_cursor_dict(b) for b in non_sub], git_message=message, defer_push=True)
            return result.get("git", {}).get("committed", False)

        if not packed_batches:
            if non_sub:
                committed |= commit_cursors()
            if enforce_vault_permissions(paths)["errors"]:
                record(paths, Outcome.ERROR, "permission_enforcement_failed")
                return {"ok": False, "status": "error", "reason": "permission_enforcement_failed"}
            git_res = None if no_commit else _sync(paths, allowed, "chore(memcore): sync snapshots", snapshots, committed)
            summary = json.dumps(dict(scanned=len(collected), skipped=skipped))
            status = _finish(paths, Outcome.NOOP, summary, git_res)
            return {"ok": status == Outcome.NOOP, "status": status, "scanned_sessions": len(collected),
                    "git": git_res, "skipped": dict(skipped), "substantive_sessions": 0, "packed_batches": 0}

        if provider is None:
            options = llm.provider_options(base_url, model)
            if not options:
                return _llm_missing()
            reachable, probe_detail = probe_endpoint_reachable(options["base_url"], timeout=2.0)
            if not reachable:
                record(paths, Outcome.NETWORK, "network_backoff")
                return {"ok": False, "status": "network_backoff", "reason": probe_detail, "cursors_advanced": 0}
            provider = OpenAICompatibleProvider(**options)

        ent_path = paths.state_dir / "entities.json"
        registry = EntityRegistry.from_file(ent_path) if ent_path.is_file() else None

        batch_results, blocked, batch_err, status = process_queue(
            paths, packed_batches, deferred, provider, registry, use_daemon, allowed,
            max_chars, max_batches, daily_token_limit, backfill, message,
        )

        if non_sub and not batch_err:
            committed |= commit_cursors()

        if enforce_vault_permissions(paths)["errors"]:
            record(paths, Outcome.ERROR, "permission_enforcement_failed")
            return {"ok": False, "status": "error", "reason": "permission_enforcement_failed"}
        git_res = None
        if not no_commit and (committed or batch_results or (non_sub and not batch_err)):
            committed |= any(item.get("git", {}).get("committed") for item in batch_results)
            git_res = _sync(paths, allowed, message, snapshots, committed)

        summary = json.dumps(dict(batches=len(batch_results), skipped=skipped))
        status = _finish(paths, status, batch_err or summary, git_res)
        return {"ok": health(status) == "PASS", "status": status, "error": batch_err, "blocked": blocked,
                "skipped": dict(skipped), "batches_run": len(batch_results), "results": batch_results, "git": git_res}
    finally:
        if lock_fd is not None:
            try:
                release_lock(lock_fd)
            except OSError:
                pass


def build_nightly_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="MemCore V4 nightly & hourly-check memory extractor.")
    p.add_argument("--vault", default="", help="Vault directory override.")
    p.add_argument("--dry-run", action="store_true", help="Scan & pack only; zero API calls or disk writes.")
    p.add_argument("--since-days", type=int, default=7)
    p.add_argument("--max-chars", type=int, default=24_000)
    p.add_argument("--max-batches", type=int, default=3)
    p.add_argument("--sources", default="agy,dsh,claude,codex")
    p.add_argument("--gemini-path", default="")
    p.add_argument("--sample-run", action="store_true")
    p.add_argument("--backfill", action="store_true")
    p.add_argument("--no-commit", action="store_true")
    p.add_argument("--hourly-check", action="store_true", help="Exit <50ms if already ran within current window.")
    p.add_argument("--force", action="store_true", help="Bypass --hourly-check window guard.")
    p.add_argument("--log-file", default="", help="Optional log file path for 2MB rotation.")
    p.add_argument("--model", default="")
    p.add_argument("--base-url", default="")
    p.add_argument("--no-daemon", action="store_true")
    p.add_argument("--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_nightly_parser().parse_args(argv)
    res = run_nightly(
        vault_dir=args.vault or None,
        dry_run=args.dry_run,
        since_days=args.since_days,
        max_chars=args.max_chars,
        max_batches=args.max_batches,
        sources=args.sources,
        gemini_path=args.gemini_path,
        sample_run=args.sample_run,
        backfill=args.backfill,
        no_commit=args.no_commit,
        model=args.model,
        base_url=args.base_url,
        hourly_check=args.hourly_check,
        force=args.force,
        log_file=Path(args.log_file).expanduser() if args.log_file else None,
        use_daemon=not args.no_daemon,
        verbose=args.verbose,
    )
    out = res
    if not args.verbose and isinstance(res.get("results"), list):
        clean_results = []
        for item in res["results"]:
            if isinstance(item, dict) and isinstance(item.get("reject_details"), list):
                slim = [{k: v for k, v in rd.items() if k != "reason"} for rd in item["reject_details"] if isinstance(rd, dict)]
                clean_results.append({**item, "reject_details": slim})
            else:
                clean_results.append(item)
        out = {**res, "results": clean_results}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1
