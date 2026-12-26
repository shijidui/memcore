"""Dual-database health check and observability diagnostics (doctor) for MemCore V4."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local, resolve_vault_tz
from memcore.ops.status import health

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from memcore.config import HOOK_CAPABLE_CLIENTS, VaultPaths, connect_sqlite_ro, load_config, source_type_from_key
from memcore.doctor_codex import check_codex_hooks_trust
from memcore.doctor_recall import summarize_recall
from memcore.doctor_runtime import check_runtime_surface
from memcore.doctor_vault import check_git_backup, check_profile_freshness, check_working_md
from memcore.ops.permissions import check_vault_permissions
from memcore.platform.ipc import endpoint_exists, endpoint_path
from memcore.retrieval.client import health_via_daemon
from memcore.storage.crash_protocol import read_ssot_rev
from memcore.storage.index_db import get_index_meta, read_index_rev


def check_embed_daemon(paths: VaultPaths) -> tuple[str, str]:
    if not endpoint_exists(paths.sock_path):
        return "FAIL", f"endpoint missing: {endpoint_path(paths.sock_path)}"
    t0 = time.perf_counter()
    resp = health_via_daemon(paths.sock_path, timeout=1.0)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    if not resp:
        return "FAIL", f"daemon unreachable on {endpoint_path(paths.sock_path)}"
    return (
        "PASS",
        f"model={resp.get('model')} dim={resp.get('dim')} matrix_chunks={resp.get('cached_chunks', 'n/a')} "
        f"index_rev={resp.get('index_rev', 'n/a')} reloads={resp.get('reload_count', 'n/a')} latency={dt_ms:.1f}ms",
    )


def check_sqlite_index(paths: VaultPaths) -> tuple[str, str]:
    if paths.index_db.is_file():
        conn = connect_sqlite_ro(paths.index_db, timeout=1.0, busy_ms=500)
        try:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            active = conn.execute("SELECT count(*) FROM chunks WHERE status = 'active'").fetchone()[0]
            inactive = conn.execute("SELECT count(*) FROM chunks WHERE status != 'active'").fetchone()[0]
            unembedded = conn.execute(
                "SELECT count(*) FROM chunks WHERE status = 'active' AND vec IS NULL"
            ).fetchone()[0]
            fts_cnt = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
            meta_rev = int(get_index_meta(conn, "index_rev", "0") or "0")
            meta_ssot = int(get_index_meta(conn, "ssot_rev", "0") or "0")
        finally:
            conn.close()

        file_rev = read_index_rev(paths.index_rev_file)
        file_ssot = read_ssot_rev(paths)
        wal_path = Path(str(paths.index_db) + "-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0

        detail = (
            f"v{ver} active={active} inactive={inactive} unembedded={unembedded} "
            f"fts={fts_cnt} index_rev={file_rev}/{meta_rev} ssot_rev={file_ssot}/{meta_ssot} wal={wal_bytes}B"
        )
        if unembedded > 0:
            return "FAIL", detail
        if fts_cnt != active or file_rev != meta_rev or file_ssot != meta_ssot or wal_bytes > 0:
            return "WARN", detail
        return "PASS", detail

    if paths.legacy_db.is_file():
        conn = connect_sqlite_ro(paths.legacy_db, timeout=1.0, busy_ms=500)
        try:
            total = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
            unembedded = conn.execute("SELECT count(*) FROM chunks WHERE vec IS NULL").fetchone()[0]
            fts_cnt = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
        finally:
            conn.close()
        msg = f"legacy memory.sqlite (run `memcore migrate-db`): chunks={total} unembedded={unembedded} fts={fts_cnt}"
        return ("FAIL" if unembedded > 0 else "WARN"), msg

    return "FAIL", f"missing both {paths.index_db} and {paths.legacy_db}"


def _open_runtime_ro(paths: VaultPaths) -> sqlite3.Connection | None:
    db = paths.runtime_db if paths.runtime_db.is_file() else paths.legacy_db
    if not db.is_file():
        return None
    return connect_sqlite_ro(db, timeout=1.0, busy_ms=500)


def check_cursors_backup(paths: VaultPaths) -> tuple[str, str]:
    conn = _open_runtime_ro(paths)
    if conn is None:
        return "FAIL", "runtime/legacy db missing"
    try:
        current = {k: [m, s, n] for k, m, s, n in conn.execute(
            "SELECT source_key,last_mtime,last_size,last_line FROM cursors")}
        db_cnt = len(current)
    except sqlite3.OperationalError:
        return "WARN", "cursors table not initialized"
    finally:
        conn.close()

    snap = paths.cursors_snapshot
    if not snap.is_file():
        return "WARN", f"state/cursors.json missing (db_cursors={db_cnt})"
    try:
        data = json.loads(snap.read_text(encoding="utf-8"))
        snapshot = data["cursors"]
        if not isinstance(snapshot, dict):
            raise ValueError("Invalid cursors")
        snap_cnt = len(snapshot)
    except Exception as exc:
        return "FAIL", f"state/cursors.json invalid: {type(exc).__name__}"
    if current != snapshot:
        return "WARN", f"cursor progress mismatch db={db_cnt} snapshot={snap_cnt}"
    return "PASS", f"db_cursors={db_cnt}, snapshot={snap_cnt}"


def check_client_mismatch(paths: VaultPaths, days: int = 7) -> tuple[str, str]:
    """Detect clients with new cursors in last 7d but 0 hook_dedup activity."""
    conn = _open_runtime_ro(paths)
    if conn is None:
        return "WARN", "runtime db missing"
    cutoff_str = (now_local() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_epoch = time.time() - days * 86400
    try:
        cur_rows = conn.execute(
            "SELECT source_key FROM cursors WHERE updated_at >= ?", (cutoff_str,)
        ).fetchall()
        ingested_counts: dict[str, int] = {}
        for (skey,) in cur_rows:
            st = source_type_from_key(str(skey))
            if st in HOOK_CAPABLE_CLIENTS:
                ingested_counts[st] = ingested_counts.get(st, 0) + 1

        dedup_counts: dict[str, int] = {}
        try:
            for (conv_id,) in conn.execute(
                "SELECT conversation_id FROM hook_dedup WHERE updated_at >= ?", (cutoff_epoch,)
            ).fetchall():
                cid = str(conv_id or "")
                if ":" in cid:
                    st = source_type_from_key(cid)
                    if st in HOOK_CAPABLE_CLIENTS:
                        dedup_counts[st] = dedup_counts.get(st, 0) + 1
        except sqlite3.OperationalError:
            pass
    except sqlite3.OperationalError:
        return "WARN", "cursors/hook_dedup not initialized"
    finally:
        conn.close()

    mismatched = [c for c, cnt in sorted(ingested_counts.items()) if cnt > 0 and dedup_counts.get(c, 0) == 0]
    summary = ", ".join(f"{c}:in={ingested_counts.get(c, 0)}/hook={dedup_counts.get(c, 0)}" for c in HOOK_CAPABLE_CLIENTS)
    if mismatched:
        return "WARN", f"ingest-without-read mismatch ({','.join(mismatched)}); {summary}"
    return "PASS", f"7d client sync ok ({summary})"


def check_recall_logs(
    paths: VaultPaths,
    days: int = 7,
    p95_warn_ms: float = 120.0,
    fb_warn: float = 0.10,
) -> tuple[str, str]:
    now = now_local()
    bounds = tuple(t.strftime("%Y-%m-%d %H:%M:%S") for t in (now - timedelta(days=days), now))
    try:
        conn = _open_runtime_ro(paths)
        if conn is None:
            return "WARN", "runtime db missing"
        try:
            rows = conn.execute(
                "SELECT mode, elapsed_ms, hit_count FROM recall_logs WHERE ts BETWEEN ? AND ?", bounds
            ).fetchall()
        finally:
            conn.close()
    except FileNotFoundError:
        return "WARN", "runtime db missing"
    except sqlite3.Error as exc:
        msg = str(exc).lower()
        if "no such table" in msg:
            return "WARN", "recall_logs table missing"
        if "locked" in msg or "busy" in msg:
            return "WARN", "recall_logs lock timeout"
        return "WARN", "recall_logs read failed"
    return summarize_recall(rows, days, p95_warn_ms, fb_warn)


def check_hook_errors(paths: VaultPaths, days: int = 7) -> tuple[str, str]:
    conn = _open_runtime_ro(paths)
    if conn is None:
        return "PASS", "runtime db not initialized"
    cutoff = (now_local() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            "SELECT client, error_type, count(*) FROM hook_errors WHERE ts >= ? GROUP BY client, error_type ORDER BY count(*) DESC",
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        return "PASS", "hook_errors table not present (legacy db)"
    finally:
        conn.close()

    total = sum(int(r[2]) for r in rows)
    if total > 0:
        top = ", ".join(f"{r[0] or '?'}:{r[1]}x{r[2]}" for r in rows[:4])
        return "WARN", f"7d_errors={total} ({top})"
    return "PASS", "7d_errors=0"


def check_nightly_runs(paths: VaultPaths, stale_hours: float = 36.0) -> tuple[str, str]:
    conn = _open_runtime_ro(paths)
    if conn is None:
        return "WARN", "runtime db missing"
    alert = False
    try:
        try:
            alert = conn.execute(
                "SELECT 1 FROM meta WHERE key IN ('last_nightly_alert','sync_pending') "
                "AND trim(value) != '' LIMIT 1"
            ).fetchone() is not None
        except sqlite3.OperationalError:
            pass
        latest = conn.execute(
            "SELECT run_at, status, turns_extracted, instr(summary,'失败'), summary='dirty_managed_tree' "
            "FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        now = now_local()
        try:
            blocked, tokens = conn.execute(
                "SELECT count(*) FILTER (WHERE status='input_blocked' OR summary='input_blocked'),"
                " coalesce(sum(prompt_tokens) FILTER (WHERE run_at >= ?),0) "
                "FROM runs WHERE run_at BETWEEN ? AND ?",
                (now.date().isoformat(), (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),
                 now.strftime("%Y-%m-%d %H:%M:%S")),
            ).fetchone()
        except sqlite3.OperationalError:
            blocked = tokens = "N/A"
    except sqlite3.OperationalError:
        return "WARN", "runs table not initialized"
    finally:
        conn.close()

    if not latest:
        return ("FAIL" if alert else "WARN"), "no runs recorded"
    latest_at, latest_status, latest_turns, failed, dirty = latest
    try:
        dt = datetime.strptime(str(latest_at), "%Y-%m-%d %H:%M:%S").replace(tzinfo=resolve_vault_tz())
        age_h = (now_local() - dt).total_seconds() / 3600.0
    except ValueError:
        age_h = 999.0
    status = health(latest_status, age_h > stale_hours or bool(failed), bool(alert or dirty))
    return status, (f"latest={latest_at} ({age_h:.1f}h ago, status={latest_status}, turns={latest_turns})"
                    f" 7d_input_blocked_rows={blocked} today_prompt_tokens={tokens}")


@vault_clock
def run_doctor(
    vault_dir: Path | str | None = None,
    codex_dir: Path | None = None,
    extra_checks: list[tuple[str, Callable[[], tuple[str, str]]]] | None = None,
    home_dir: Path | None = None,
    use_daemon: bool = True,
) -> list[tuple[str, str, str]]:
    paths = VaultPaths.from_dir(vault_dir)
    dcfg = load_config(paths).get("doctor", {})

    def runtime_check(check, **kwargs):
        # A locked runtime DB must not suppress the remaining doctor output.
        try:
            return check(paths, **kwargs)
        except sqlite3.Error as exc:
            msg = str(exc).lower()
            return "WARN", ("runtime db lock timeout" if ("locked" in msg or "busy" in msg) else "runtime db read failed")

    results: list[tuple[str, str, str]] = [
        ("embed-daemon", *(check_embed_daemon(paths) if use_daemon else ("WARN", "skipped (--no-daemon)"))),
        ("sqlite-index", *check_sqlite_index(paths)),
        ("cursors-backup", *runtime_check(check_cursors_backup)),
        ("client-mismatch", *runtime_check(check_client_mismatch)),
        ("codex-hooks-trust", *check_codex_hooks_trust(codex_dir=codex_dir)),
        ("runtime-surface", *check_runtime_surface(paths, home_dir=home_dir, use_daemon=use_daemon)),
        ("recall-logs", *check_recall_logs(
            paths,
            p95_warn_ms=float(dcfg.get("recall_p95_warn_ms", 120.0)),
            fb_warn=float(dcfg.get("fallback_rate_warn", 0.10)),
        )),
        ("hook-errors", *runtime_check(check_hook_errors)),
        ("nightly-runs", *runtime_check(check_nightly_runs, stale_hours=float(dcfg.get("stale_nightly_hours", 36.0)))),
        ("working-md", *check_working_md(paths)),
        ("profile-freshness", *check_profile_freshness(paths)),
        ("permissions", *check_vault_permissions(paths)),
        ("git-backup", *check_git_backup(paths)),
    ]
    for name, fn in extra_checks or []:
        results.append((name, *fn()))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MemCore V4 health check & diagnostics.")
    parser.add_argument("--vault", default="", help="Vault directory override.")
    parser.add_argument("--codex-dir", default="", help="Optional Codex config directory override.")
    parser.add_argument("--no-daemon", action="store_true", help="Skip the optional embedding endpoint probe.")
    parser.add_argument("--full", action="store_true", help="Also run unit tests if present.")
    args = parser.parse_args(argv)

    paths = VaultPaths.from_dir(args.vault or None)
    codex_override = Path(args.codex_dir).expanduser() if args.codex_dir else None
    results = run_doctor(vault_dir=paths.root, codex_dir=codex_override, use_daemon=not args.no_daemon)

    if args.full:
        tests_dir = paths.root / "tests"
        unit_dir = tests_dir / "unit"
        target_dir = unit_dir if unit_dir.is_dir() else tests_dir
        if target_dir.is_dir():
            t0 = time.perf_counter()
            sub_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            if (paths.root / "src").is_dir():
                sub_env["PYTHONPATH"] = str(paths.root / "src")
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(target_dir)],
                env=sub_env, capture_output=True, text=True, check=False,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            status = "PASS" if proc.returncode == 0 else "FAIL"
            results.append(("unit-tests", status, f"exit={proc.returncode} in {dt_ms:.0f}ms"))

    has_fail = False
    for name, status, detail in results:
        if status == "FAIL":
            has_fail = True
        print(f"[{status}] {name:18s} {detail}")
    return 1 if has_fail else 0
