"""Sanitized UI read projections: cursor browsing, whitelisted diagnostics, and search explanations."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
from typing import Any

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.doctor_runtime import inspect_client_hooks
from memcore.mcp import views
from memcore.ops.ingest_policy import resolve_policies
from memcore.ops.tx_git import resolve_git_sync_policy
from .browse import browse_memories

__all__ = [
    "browse_memories",
    "detect_client_configs",
    "sanitize_doctor_checks",
    "search_with_diagnostics",
    "vault_capabilities",
    "vault_stats",
]

_INT_KV_RE = re.compile(r"\b([a-zA-Z0-9_]+)=(\d+)\b")
_FLOAT_MS_RE = re.compile(r"\blatency=([0-9]+(?:\.[0-9]+)?)ms\b")
_FRAC_KV_RE = re.compile(r"\b(hooks|plists)=(\d+)/(\d+)\b")
_SAFE_INT_METRICS: dict[str, tuple[str, ...]] = {
    "sqlite-index": ("active", "inactive", "unembedded", "corrupt_vec", "fts"),
    "hook-sources": ("mismatch", "source_span", "cache_only", "missing_active", "invalid"),
    "embed-daemon": ("dim", "matrix_chunks", "index_rev", "reloads"),
    "cursors-backup": ("db_cursors", "snapshot"),
    "hook-errors": ("7d_errors", "recent_1d_errors"),
    "recall-logs": ("7d_rows", "active", "recent_1d_active", "recent_1d_fallback"),
    "working-md": ("chars",),
    "profile-freshness": ("checked",),
    "git-backup": ("dirty",),
}


def _safe_hint(name: str, status: str, detail: str) -> tuple[str, str]:
    low = detail.lower()
    if status == "PASS":
        if name == "sqlite-index" and "mode=lexical" in low:
            return "index_lexical_ok", "hint_index_lexical_ok"
        return "ok", ""
    if name == "embed-daemon":
        if "skipped" in low:
            return "daemon_disabled", "hint_daemon_optional"
        return "daemon_offline", "hint_start_daemon"
    if name == "sqlite-index":
        if "corrupt_vec=" in low:
            return "index_corrupt_vec", "hint_run_rebuild"
        if "mode=partial_lexical" in low:
            return "index_partial_unembedded", "hint_index_partial_unembedded"
        if "missing" in low:
            return "index_missing", "hint_run_sync"
        if "unembedded=" in low and "unembedded=0" not in low:
            return "index_unembedded", "hint_run_sync"
        return "index_drift", "hint_run_sync"
    if name == "hook-sources":
        if "no split index" in low:
            return "hook_sources_no_split", "hint_hook_sources_no_split"
        if "cannot verify" in low:
            return "hook_sources_unreadable", "hint_hook_sources_unreadable"
        return "hook_sources_drift", "hint_hook_sources"
    if name == "runtime-surface":
        if "stale" in low:
            return "daemon_stale", "hint_reload_daemon"
        return "runtime_drift", "hint_run_onboard"
    if name == "git-backup":
        if "not a git repository" in low:
            return "git_not_repo", "hint_git_optional"
        if "origin=not configured" in low:
            return "git_no_origin", "hint_git_origin"
        return "git_dirty", "hint_git_clean"
    if name == "profile-freshness":
        return "profile_stale", "hint_review_profile"
    if name == "working-md":
        return "working_issue", "hint_check_working"
    if name == "permissions":
        return "permissions_issue", "hint_fix_permissions"
    if name == "nightly-runs":
        return "nightly_idle", "hint_nightly_optional"
    return f"{name.replace('-', '_')}_{status.lower()}", f"hint_{name.replace('-', '_')}"


def sanitize_doctor_checks(raw_checks: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """Whitelist-only doctor projection. Never leaks raw detail, origin_url, file paths, or tracebacks."""
    sanitized: list[dict[str, Any]] = []
    for name, status, detail in raw_checks:
        text = str(detail or "")
        metrics: dict[str, Any] = {}
        allowed_ints = _SAFE_INT_METRICS.get(name, ())
        metric_src = re.sub(r",?\s*origin=.*$", "", text, flags=re.I) if name == "git-backup" else text
        if allowed_ints:
            for key, val in _INT_KV_RE.findall(metric_src):
                if key in allowed_ints:
                    metrics[key] = int(val)
        if name == "embed-daemon":
            m_lat = _FLOAT_MS_RE.search(text)
            if m_lat:
                metrics["latency_ms"] = round(float(m_lat.group(1)), 1)
        elif name == "sqlite-index":
            m_wal = re.search(r"\bwal=(\d+)B\b", text)
            if m_wal:
                metrics["wal_bytes"] = int(m_wal.group(1))
            if "mode=lexical" in text:
                metrics["mode"] = "lexical"
            elif "mode=partial_lexical" in text:
                metrics["mode"] = "partial_lexical"
        elif name == "runtime-surface":
            for key, ok_n, tot_n in _FRAC_KV_RE.findall(text):
                metrics[f"{key}_ok"] = int(ok_n)
                metrics[f"{key}_total"] = int(tot_n)
            metrics["daemon_fresh"] = "daemon=fresh" in text
        elif name == "git-backup":
            low = text.lower()
            metrics["is_repo"] = "not a git repository" not in low
            metrics["has_origin"] = "origin=" in low and "origin=not configured" not in low
        code, hint_key = _safe_hint(name, status, text)
        sanitized.append({"name": name, "status": status, "code": code, "metrics": metrics, "hint_key": hint_key})
    return sanitized


def vault_capabilities(paths: VaultPaths, *, use_daemon: bool) -> dict[str, Any]:
    ingest, llm = resolve_policies(paths)
    git = resolve_git_sync_policy(paths)
    model_dir = paths.embed_model_dir
    model_installed = model_dir.is_dir() and any(model_dir.glob("*.onnx"))
    return {
        "ingest_enabled": bool(ingest.enabled and ingest.valid),
        "ingest_sources": list(ingest.sources) if ingest.sources is not None else [],
        "llm_enabled": bool(llm.enabled),
        "llm_configured": bool(llm.enabled and (llm.legacy_fallback or (llm.base_url and llm.model))),
        "git_enabled": bool(git.enabled),
        "git_auto_commit": bool(git.auto_commit),
        "git_auto_push": bool(git.auto_push),
        "daemon_enabled": bool(use_daemon),
        "model_installed": bool(model_installed),
    }


def detect_client_configs(paths: VaultPaths, home_dir: Path | None = None) -> dict[str, str]:
    statuses, _ = inspect_client_hooks(home_dir or Path.home(), paths.root)
    return statuses


def vault_stats(paths: VaultPaths) -> dict[str, int]:
    counts: Counter[str] = Counter()
    entities: set[str] = set()
    if paths.observations_dir.is_dir():
        for chunk in views._observations(paths):
            counts[chunk.status] += 1
            if chunk.status == "active":
                entities.update(views._entities(chunk))
    return {
        "active_memories": int(counts.get("active", 0)),
        "superseded_memories": int(counts.get("superseded", 0)),
        "retracted_memories": int(counts.get("retracted", 0)),
        "total_memories": int(sum(counts.values())),
        "entities_count": len(entities),
    }


def _index_active_count(paths: VaultPaths) -> int | None:
    if not paths.index_db.is_file():
        return None
    try:
        conn = connect_sqlite_ro(paths.index_db, timeout=0.5, busy_ms=100)
        try:
            return int(conn.execute("SELECT count(*) FROM chunks WHERE status='active'").fetchone()[0])
        finally:
            conn.close()
    except Exception:
        return None


def search_with_diagnostics(
    paths: VaultPaths,
    query: str,
    *,
    cwd: str = "",
    top_k: int = 10,
    mode: str = "explicit",
    use_daemon: bool = True,
) -> dict[str, Any]:
    """Run explicit/hook search and attach non-leaking empty_reason, degraded_reason & uncertainty."""
    data = views.search(paths, query, cwd=cwd, top_k=top_k, explain=True, use_daemon=use_daemon, mode=mode)
    trace = data.get("trace") or {}
    degraded_reason = ""
    if trace.get("daemon_protocol_mismatch"):
        degraded_reason = "daemon_protocol_mismatch"
    elif trace.get("skip_reason") == "daemon_timeout":
        degraded_reason = "daemon_timeout"

    empty_reason = ""
    if not data.get("hits"):
        skip = str(trace.get("skip_reason") or "")
        rmode = str(trace.get("mode") or "")
        if skip == "privacy":
            empty_reason = "privacy"
        elif rmode == "no_db":
            empty_reason = "no_index"
        elif skip == "daemon_timeout":
            empty_reason = "daemon_timeout"
        elif rmode == "policy_short_circuit" or (rmode == "skipped" and skip not in ("", "privacy")):
            empty_reason = "policy_blocked"
        else:
            has_md = paths.observations_dir.is_dir() and any(paths.observations_dir.glob("*.md"))
            idx_cnt = _index_active_count(paths)
            empty_reason = "index_unsynced" if (has_md and idx_cnt == 0) else "no_match"

    return {
        # Hook previews retain the same response shape without explicit warnings.
        "uncertain": False,
        "uncertainty_reason": "",
        **data,
        "mode": mode,
        "empty_reason": empty_reason,
        "degraded_reason": degraded_reason,
        "cwd_unmatched": bool(trace.get("cwd_unmatched")),
    }
