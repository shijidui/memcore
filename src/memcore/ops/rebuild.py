"""Lossless disaster recovery (`memcore rebuild`) from pure-text SSOT & snapshots."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from memcore.adapters import load_adapters_checked
from memcore.config import VaultPaths
from memcore.ops.permissions import enforce_vault_permissions
from memcore.state.working_sm import parse_working_md_to_state, save_working_state
from memcore.storage.crash_protocol import read_ssot_rev, reconcile_crash_state
from memcore.storage.batch import manifest
from memcore.storage.index_db import sync_index_db
from memcore.storage.locks import VaultWriteLock
from memcore.storage.runtime_db import open_runtime_db, restore_cursors_from_snapshot


def rebuild_vault(
    paths: VaultPaths,
    use_daemon: bool = True,
    sock_path: Path | None = None,
    *, force: bool = False,
) -> dict[str, Any]:
    """Rebuild `.index/` (runtime.sqlite + index.sqlite) and external adapter DBs from text SSOT."""
    paths.index_dir.mkdir(parents=True, exist_ok=True)
    paths.state_dir.mkdir(parents=True, exist_ok=True)

    with VaultWriteLock(paths.write_lock_file, timeout=15.0):
        if manifest(paths).exists():
            reconcile_crash_state(paths, use_daemon, sock_path, hold_lock=False)
        # 1. Restore state/working.json from working.md if absent
        working_json = paths.state_dir / "working.json"
        working_bootstrapped = False
        if not working_json.is_file() and paths.working_md.is_file():
            st = parse_working_md_to_state(paths.working_md.read_text(encoding="utf-8", errors="replace"))
            save_working_state(working_json, st)
            working_bootstrapped = True

        # 2. Rebuild runtime.sqlite & restore cursors from state/cursors.json
        rt_conn = open_runtime_db(paths.runtime_db, timeout=5.0, busy_ms=1500)
        try:
            conflicts = []
            cursors_restored = restore_cursors_from_snapshot(rt_conn, paths.cursors_snapshot, force=force, conflicts=conflicts)
            total_cursors = int(rt_conn.execute("SELECT count(*) FROM cursors").fetchone()[0])
        finally:
            rt_conn.close()

        # 3. Rebuild full bi-temporal index.sqlite (active + inactive chunks, active chunks_fts)
        ssot_rev = read_ssot_rev(paths)
        sync_res = sync_index_db(
            paths,
            use_daemon=use_daemon,
            sock_path=sock_path,
            ssot_rev=ssot_rev,
            force_rev_bump=True,
        )

        # 4. Restore all external adapters
        adapter_results: dict[str, Any] = {}
        adapters, adapter_errors = load_adapters_checked(paths)
        for adapter in adapters:
            try:
                result = adapter.restore_from_snapshot()
                valid = isinstance(result, dict) and (
                    result.get("restored") is True
                    or result.get("ok") is True
                    or result.get("reason") == "db_already_exists"
                )
                if not valid or result.get("ok") is False:
                    raise ValueError("Restore failed")
                json.dumps(result, allow_nan=False)
                adapter_results[adapter.name] = result
            except (Exception, SystemExit):
                adapter_errors.append(dict(name=adapter.name, error="restore_failed"))

        # 5. Enforce least-privilege 0700/0600 permissions across Vault
        perm_res = enforce_vault_permissions(paths)

    return {
        "ok": not adapter_errors and not perm_res["errors"],
        "adapter_errors": adapter_errors,
        "working_bootstrapped": working_bootstrapped,
        "cursors_restored": cursors_restored,
        "cursor_conflicts": conflicts,
        "total_cursors": total_cursors,
        "index": sync_res,
        "adapters": adapter_results,
        "permissions": perm_res,
    }
