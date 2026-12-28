"""Four-step unidirectional crash-safe commit protocol and startup reconciliation.

Order of mutations (V4 §1.1 #1 & §4.2):
  Step 1: Atomic SSOT text writes + increment `state/ssot.rev`
  Step 2: `index.sqlite` single-tx sync (updating `meta['ssot_rev']`)
          + `PRAGMA wal_checkpoint(TRUNCATE)` + atomic `.index/index.rev`
  Step 3: `runtime.sqlite` single-tx cursor advance & runs ledger
  Step 4: Atomic export `state/cursors.json`
"""

from __future__ import annotations

from contextlib import nullcontext
import sqlite3
import json
from memcore.storage.runtime_commit import apply_runtime
from memcore.storage.batch import manifest, prepare, replay
from collections.abc import Callable
from pathlib import Path
from typing import Any

from memcore.config import (
    VaultPaths,
    atomic_write_text,
    connect_sqlite_ro,
)
from memcore.model_identity import Identity, guard_ingest
from memcore.storage.index_db import get_index_meta, sync_index_db
from memcore.storage.obs_parser import unique_observations
from memcore.storage.locks import FileSnapshotGuard, VaultWriteLock


def read_ssot_rev(paths: VaultPaths) -> int:
    try:
        raw = paths.ssot_rev_file.read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else 0
    except OSError:
        return 0


def write_ssot_rev(paths: VaultPaths, rev: int) -> None:
    atomic_write_text(paths.ssot_rev_file, f"{max(0, int(rev))}\n", mode=0o600)


def _read_index_ssot_rev(paths: VaultPaths) -> int | None:
    if not paths.index_db.is_file():
        return None
    conn = connect_sqlite_ro(paths.index_db, timeout=1.0, busy_ms=500)
    try:
        raw = get_index_meta(conn, "ssot_rev", "")
        return int(raw) if raw.isdigit() else 0
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def reconcile_crash_state(
    paths: VaultPaths,
    use_daemon: bool = True,
    sock_path: Path | None = None,
    hold_lock: bool = True,
    lock_timeout: float = 5.0,
    embed_model_tag: str | None = None,
    git_message: str = "",
) -> dict[str, Any]:
    """Detect `state/ssot.rev != index.meta['ssot_rev']` and idempotently replay Step 2."""

    def _run() -> dict[str, Any]:
        ssot_rev = read_ssot_rev(paths)
        pending = manifest(paths)
        recovered = []
        batch = None
        pinned = None
        if pending.is_file():
            batch = json.loads(pending.read_text(encoding="utf-8"))
            saved = (batch.get("runtime") or {}).get("model_identity")
            if saved:
                pinned = guard_ingest(paths, use_daemon, sock_path, Identity(*saved))
            recovered = replay(paths, batch, ssot_rev)
            ssot_rev = batch["rev"]
        idx_ssot_rev = _read_index_ssot_rev(paths)
        needs_sync = batch is not None or idx_ssot_rev is None or idx_ssot_rev != ssot_rev
        if not needs_sync:
            return {
                "reconciled": False,
                "ssot_rev": ssot_rev,
                "prev_index_ssot_rev": idx_ssot_rev,
            }
        sync_res = sync_index_db(
            paths=paths,
            use_daemon=use_daemon,
            sock_path=sock_path,
            ssot_rev=ssot_rev,
            embed_model_tag=embed_model_tag,
            force_rev_bump=True,
            expected_identity=pinned,
        )
        receipts = []
        if batch:
            cursor_text = []
            effects = batch.get("runtime")
            if effects:
                if pinned:
                    guard_ingest(paths, use_daemon, sock_path, pinned)
                apply_runtime(paths, effects, batch["batch_id"], recovering=True, cursor_text=cursor_text)
                receipts = (effects.get("run") or {}).get("receipts", [])
                if effects.get("cursors"):
                    recovered.append("state/cursors.json")
            if git_message and "git" not in batch:
                batch["git"] = dict(message=git_message, before={})
            if batch.get("git"):
                from memcore.ops.tx_git import stage_batch
                stage_batch(paths, batch, cursor_text)
            pending.unlink()
        return {
            "recovered_files": recovered,
            "receipts": receipts,
            "reconciled": True,
            "ssot_rev": ssot_rev,
            "prev_index_ssot_rev": idx_ssot_rev,
            "sync": sync_res,
        }

    if hold_lock:
        with VaultWriteLock(paths.write_lock_file, timeout=lock_timeout):
            return _run()
    return _run()


class FourStepCommitter:
    """Executes the V4 lock-guarded four-step unidirectional commit protocol."""

    def __init__(
        self,
        paths: VaultPaths,
        use_daemon: bool = True,
        sock_path: Path | None = None,
        lock_timeout: float = 5.0,
        embed_model_tag: str | None = None,
        fault_injector: Callable[[str], None] | None = None,
        expected_identity=None,
    ) -> None:
        self.paths = paths
        self.use_daemon = use_daemon
        self.sock_path = sock_path
        self.lock_timeout = lock_timeout
        self.embed_model_tag = embed_model_tag
        self.fault_injector = fault_injector
        self.expected_identity = expected_identity

    def commit(
        self,
        ssot_writes: dict[Path, str] | None = None,
        cursor_updates: list[dict[str, Any]] | None = None,
        run_record: dict[str, Any] | None = None,
        snapshot_guard: FileSnapshotGuard | None = None,
        reject_records: list[dict[str, Any]] | None = None,
        *, hold_lock: bool = True, git_message: str = "", defer_push: bool = False,
    ) -> dict[str, Any]:
        lock = VaultWriteLock(self.paths.write_lock_file, timeout=self.lock_timeout) if hold_lock else nullcontext()
        with lock:
            pinned = self.expected_identity
            if pinned or cursor_updates or (run_record or {}).get("reservation"):
                pinned = guard_ingest(self.paths, self.use_daemon, self.sock_path, pinned)
            reconcile_info = reconcile_crash_state(
                self.paths,
                use_daemon=self.use_daemon,
                sock_path=self.sock_path,
                hold_lock=False,
                embed_model_tag=self.embed_model_tag,
            )

            intent = None
            git_result = {}
            if git_message:
                from memcore.ops.tx_git import batch_intent
                intent, skipped = batch_intent(self.paths, ssot_writes or {}, git_message, nightly=defer_push)
                if skipped:
                    git_result["git"] = skipped

            ssot_writes = dict(ssot_writes or {})

            for _ in unique_observations(self.paths, ssot_writes):
                pass

            # Step 1: Atomic SSOT writes + ssot.rev bump
            cur_ssot = read_ssot_rev(self.paths)
            effects = dict(cursors=cursor_updates, run=run_record, rejects=reject_records)
            ingest = (run_record or {}).get("reservation") or (cursor_updates and not ssot_writes)
            if pinned:
                effects["model_identity"] = pinned
            journal = effects if ingest else None
            batch = prepare(self.paths, ssot_writes, cur_ssot + 1, runtime=journal, git=intent, guard=snapshot_guard)
            new_ssot = cur_ssot
            if batch:
                replay(self.paths, batch, cur_ssot, self.fault_injector)
                new_ssot = batch["rev"]

            if self.fault_injector is not None:
                self.fault_injector("after_step1")

            # Step 2: index.sqlite single-tx sync + TRUNCATE + atomic index.rev
            sync_res = sync_index_db(
                self.paths,
                use_daemon=self.use_daemon,
                sock_path=self.sock_path,
                ssot_rev=new_ssot,
                embed_model_tag=self.embed_model_tag,
                force_rev_bump=bool(batch and batch["entries"]),
                expected_identity=pinned,
            )

            if self.fault_injector is not None:
                self.fault_injector("after_step2")

            if pinned:
                guard_ingest(self.paths, self.use_daemon, self.sock_path, pinned)
            cursor_text = []
            cursors_written = rejects_written = exported_cursors = 0
            if cursor_updates or run_record or reject_records:
                counts = apply_runtime(self.paths, effects, batch["batch_id"] if batch else None,
                                       self.fault_injector, cursor_text=cursor_text)
                cursors_written, rejects_written, exported_cursors = counts
            elif self.fault_injector:
                self.fault_injector("after_step3")

            if batch:
                tx = None
                if intent:
                    from memcore.ops.tx_git import stage_batch, finish_snapshot_tx
                    tx = stage_batch(self.paths, batch, cursor_text)
                manifest(self.paths).unlink()
                if tx:
                    git_result["git"] = finish_snapshot_tx(self.paths, tx, push=not defer_push)
            return {
                **git_result,
                "reconcile": reconcile_info,
                "written_paths": [e["name"] for e in batch["entries"]] + ["state/ssot.rev"] if batch and batch["entries"] else [],
                "ssot_rev": new_ssot,
                "sync": sync_res,
                "cursors_written": cursors_written,
                "rejects_written": rejects_written,
                "exported_cursors": exported_cursors,
            }
