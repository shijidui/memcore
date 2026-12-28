"""Read-only runtime surface drift checks (3-client hooks, launchd plists, daemon freshness).

Security & isolation invariants:
  - Strictly read-only; never modifies configs, databases, or background services.
  - When inspecting `~/.claude/settings.json`, reads ONLY the top-level `hooks` key.
  - Skips host-level checks automatically when inspecting a temporary sandbox vault
    (unless `home_dir` is explicitly provided for unit tests).
"""

from __future__ import annotations

from memcore.timeutil import resolve_vault_tz

import json
import memcore
import os
import re
from memcore.ops.launchd import installed_runtime
import plistlib
import shlex
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.doctor_vault import extract_json_object_key, parse_hook_options
from memcore.retrieval.client import health_via_daemon

_DAEMON_EXTRA_FILES = (
    "platform/ipc.py",
    "platform/fs_acl.py",
    "platform/locks.py",
    "config.py",
    "timeutil.py",
    "model_identity.py",
    "state/entities.py",
    "storage/index_db.py",
    "storage/locks.py",
)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_sandbox_vault(vault_root: Path) -> bool:
    tmp_roots = (Path(tempfile.gettempdir()), Path("/tmp"), Path("/private/tmp"))
    return any(_is_within(vault_root, t) for t in tmp_roots)


def _extract_commands(entries: Any) -> list[str]:
    cmds: list[str] = []
    if not isinstance(entries, list):
        return cmds
    for item in entries:
        if not isinstance(item, dict):
            continue
        cmd = item.get("command")
        if isinstance(cmd, str) and cmd.strip():
            cmds.append(cmd)
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                    cmds.append(sub["command"])
    return cmds


def _same_path(raw: str, target: Path) -> bool:
    if not raw or raw.startswith("-"):
        return False
    try:
        return Path(raw).expanduser().resolve() == target.resolve()
    except OSError:
        return False


def _matches_hook(cmd: str, vault_root: Path, client: str, event: str) -> bool:
    expected_script = vault_root / "bin" / "agent_hook.py"
    try:
        tokens = shlex.split(cmd, posix=os.name != "nt")
        if os.name == "nt":
            tokens = [t.strip('"') for t in tokens]
    except ValueError:
        return False
    if not tokens:
        return False
    exe = Path(tokens[0]).name.lower()
    args = tokens[1:]
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", exe):
        while args and args[0] in ("-I", "-B"):
            args.pop(0)
    elif _same_path(tokens[0], expected_script):
        args = tokens
    elif exe not in ("memcore", "memcore.exe") or args[:1] != ["hook"]:
        return False
    script = bool(args and _same_path(args[0], expected_script))
    if script:
        hook_args = args[1:]
    elif args[:3] == ["-m", "memcore.cli", "hook"]:
        hook_args = args[3:]
    elif exe in ("memcore", "memcore.exe") and args[:1] == ["hook"]:
        hook_args = args[1:]
    else:
        return False
    opts = parse_hook_options(hook_args)
    if opts is None:
        return False
    bound = (script and "--vault" not in opts) or _same_path(opts.get("--vault", ""), vault_root)
    return bound and opts.get("--client") == client and opts.get("--event") == event


def inspect_client_hooks(home: Path, vault_root: Path) -> tuple[dict[str, str], list[str]]:
    plugins = home / ".gemini" / "config" / "plugins"
    agy = "memcore" if (plugins / "memcore" / "hooks.json").is_file() else "personal-memory"
    specs = (
        ("antigravity", plugins / agy / "hooks.json", (agy, "hooks"), ("SessionStart", "PreInvocation")),
        ("codex", home / ".codex" / "hooks.json", ("hooks",), ("SessionStart", "UserPromptSubmit")),
        ("claude", home / ".claude" / "settings.json", ("hooks",), ("SessionStart", "UserPromptSubmit")),
    )
    statuses, issues = {}, []
    for client, cfg_path, root_keys, req_events in specs:
        if not cfg_path.is_file():
            statuses[client] = "not_connected"
            issues.append(f"hook:{client} config missing")
            continue
        try:
            _, section = extract_json_object_key(cfg_path.read_text(encoding="utf-8"), root_keys)
        except Exception as exc:
            statuses[client] = "partial"
            issues.append(f"hook:{client} invalid json ({type(exc).__name__})")
            continue
        if not isinstance(section, dict):
            statuses[client] = "not_connected"
            issues.append(f"hook:{client} missing '{root_keys[0]}' section")
            continue
        matched = [ev for ev in req_events if any(_matches_hook(c, vault_root, client, ev) for c in _extract_commands(section.get(ev)))]
        missing = [ev for ev in req_events if ev not in matched]
        statuses[client] = "connected" if not missing else ("partial" if matched else "not_connected")
        if missing:
            issues.append(f"hook:{client} drift({','.join(missing)})")
    return statuses, issues


def _check_client_hooks(home: Path, vault_root: Path) -> tuple[int, int, list[str]]:
    statuses, issues = inspect_client_hooks(home, vault_root)
    return sum(v == "connected" for v in statuses.values()), len(statuses), issues


def _check_launchd_plists(home: Path, vault_root: Path) -> tuple[int, int, list[str]]:
    agents_dir = home / "Library" / "LaunchAgents"
    ok_plists = 0
    issues: list[str] = []

    for role, names in (
        ("embed", ("io.memcore.embed-daemon.plist", "io.memcore.embed.plist", "*personal-memory-embed.plist")),
        ("nightly", ("io.memcore.nightly.plist", "*personal-memory-nightly.plist")),
    ):
        matches = [p for name in names for p in agents_dir.glob(name)]
        if not matches:
            issues.append(f"plist:{role} missing")
            continue
        if len(matches) > 1:
            issues.append(f"plist:{role} duplicate")
        try:
            with matches[0].open("rb") as fh:
                data = plistlib.load(fh)
            args = [str(x) for x in (data.get("ProgramArguments") or [])]
            bad = []
            if not any(_same_path(a, vault_root) for a in args):
                bad.append("vault")
            if role == "nightly":
                if "nightly" not in args or "--hourly-check" not in args:
                    bad.append("args")
            else:
                if "daemon" not in args:
                    bad.append("args")
                if data.get("ProcessType") != "Interactive":
                    bad.append(f"ProcessType={data.get('ProcessType')}")
                if data.get("Nice") is not None:
                    bad.append(f"Nice={data.get('Nice')}")
            if bad:
                issues.append(f"plist:{role} drift({','.join(bad)})")
            else:
                ok_plists += 1
        except Exception as exc:
            issues.append(f"plist:{role} unreadable ({type(exc).__name__})")
    return ok_plists, 2, issues


def _latest_daemon_source_mtime(code_root: Path | None = None) -> tuple[float | None, str]:
    if code_root is None:
        if not memcore.__file__:
            return None, "package path unavailable"
        code_root = Path(memcore.__file__).resolve().parent
    pkg_root = code_root if code_root.name == "memcore" else code_root / "src/memcore"
    if not (pkg_root / "retrieval" / "daemon.py").is_file():
        return None, "daemon source missing"
    latest_mtime = 0.0
    latest_rel = ""
    candidates: list[Path] = []
    ret_dir = pkg_root / "retrieval"
    if ret_dir.is_dir():
        candidates.extend(p for p in ret_dir.rglob("*.py") if "__pycache__" not in p.parts)
    for rel in _DAEMON_EXTRA_FILES:
        p = pkg_root / rel
        if p.is_file():
            candidates.append(p)
    for p in candidates:
        try:
            mt = p.stat().st_mtime
        except OSError:
            return None, "daemon source unreadable"
        if mt > latest_mtime:
            latest_mtime = mt
            latest_rel = str(p.relative_to(code_root))
    return (latest_mtime, latest_rel) if latest_rel else (None, "daemon source unavailable")


def check_daemon_freshness(
    paths: VaultPaths,
    daemon_health: dict[str, Any] | None = None,
    code_root: Path | None = None,
) -> dict[str, Any]:
    """Compare live embed_daemon started_at against daemon-loaded Python source mtimes."""
    resp = daemon_health if daemon_health is not None else health_via_daemon(paths.sock_path, timeout=1.0)
    if not resp or not resp.get("ok"):
        return {"reachable": False, "stale": False, "detail": "daemon unreachable", "started_at": None, "pid": None}
    raw_started = resp.get("started_at")
    pid = resp.get("pid")
    if not isinstance(raw_started, (int, float)) or float(raw_started) <= 0:
        return {
            "reachable": True,
            "stale": True,
            "detail": "daemon missing started_at (old process; reload launchd)",
            "started_at": None,
            "pid": pid,
        }
    started_at = float(raw_started)
    ts_str = datetime.fromtimestamp(started_at, tz=resolve_vault_tz()).strftime("%m-%d %H:%M")
    if code_root is None and installed_runtime():
        code_root = Path(memcore.__file__).resolve().parent
    if resp.get("package_path"):
        package = Path(resp["package_path"])
        if not package.is_file():
            return dict(reachable=True, stale=False, unknown=True, detail="daemon package missing (freshness unknown)",
                        started_at=started_at, pid=pid)
        if installed_runtime() and package.resolve() != Path(memcore.__file__).resolve():
            return dict(reachable=True, stale=True, detail="daemon package drift", started_at=started_at, pid=pid)
        code_root = code_root or package.parent
    if code_root is None and not installed_runtime():
        code_root = paths.root  # legacy health has no package_path
    latest_mtime, latest_rel = _latest_daemon_source_mtime(code_root)
    if latest_mtime is None:
        return dict(reachable=True, stale=False, unknown=True, detail=latest_rel + " (freshness unknown)",
                    started_at=started_at, pid=pid)
    if latest_mtime > started_at + 2.0:
        return {
            "reachable": True,
            "stale": True,
            "detail": f"stale daemon ({latest_rel} modified after start {ts_str}; reload launchd)",
            "started_at": started_at,
            "pid": pid,
            "newest_file": latest_rel,
        }
    return {
        "reachable": True,
        "stale": False,
        "detail": f"fresh(pid={pid}, started={ts_str})",
        "started_at": started_at,
        "pid": pid,
    }


def inspect_runtime_surface(
    paths: VaultPaths,
    home_dir: Path | None = None,
    daemon_health: dict[str, Any] | None = None,
    code_root: Path | None = None,
    use_daemon: bool = True,
) -> dict[str, Any]:
    """Structured runtime surface report used by both `doctor` and `bin/dev_check.py`."""
    if home_dir is None and _is_sandbox_vault(paths.root):
        return dict(skipped=True, status="PASS", detail="skipped (sandbox vault)",
                    hooks_ok=0, hooks_total=0, hooks_issues=[], plists_ok=0, plists_total=0,
                    plist_issues=[], daemon={"reachable": False, "stale": False, "detail": "skipped"})
    home = home_dir or Path.home()
    hooks_ok, hooks_total, hooks_issues = _check_client_hooks(home, paths.root)
    plists_ok, plists_total, plist_issues = _check_launchd_plists(home, paths.root)
    daemon = (check_daemon_freshness(paths, daemon_health=daemon_health, code_root=code_root)
              if use_daemon else {"reachable": False, "stale": False, "detail": "skipped (--no-daemon)"})

    issues = [*hooks_issues, *plist_issues]
    if use_daemon and (not daemon["reachable"] or daemon["stale"] or daemon.get("unknown")):
        issues.append(str(daemon["detail"]))
    summary = f"hooks={hooks_ok}/{hooks_total} plists={plists_ok}/{plists_total} daemon={daemon['detail']}"
    if issues:
        summary += "; issues: " + "; ".join(issues)
    return dict(skipped=False, status="WARN" if issues else "PASS", detail=summary, daemon=daemon,
                hooks_ok=hooks_ok, hooks_total=hooks_total, hooks_issues=hooks_issues,
                plists_ok=plists_ok, plists_total=plists_total, plist_issues=plist_issues)


def verify_installed_runtime(paths: VaultPaths, expected_version: str, expected_pkg_root: Path) -> tuple[str, str]:
    """Strict cutover check. Pin the memcore package directory and configured model on disk."""
    from memcore.model_identity import disk_identity
    try:
        package = Path(memcore.__file__).resolve(strict=True)
        root = Path(expected_pkg_root).resolve(strict=True)
        if not installed_runtime() or _is_within(package, paths.root / "src"):
            return "FAIL", "not an isolated installation"
        if package.parent != root or not package.is_file():
            return "FAIL", "unexpected package root"
        if not expected_version or memcore.__version__ != expected_version:
            return "FAIL", "package version drift"
        health = health_via_daemon(paths.sock_path, timeout=1)
        if not health or not health.get("ok") or health.get("version") != expected_version:
            return "FAIL", "daemon offline or version drift"
        if not _same_path(health.get("package_path"), package):
            return "FAIL", "daemon package drift"
        model = disk_identity(paths)
        if not model.fingerprint or health.get("model_fingerprint") != model.fingerprint:
            return "FAIL", "model fingerprint drift"
        return "PASS", "installed package, daemon and model verified"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        return "FAIL", f"cannot verify runtime ({type(exc).__name__})"


def check_runtime_surface(
    paths: VaultPaths,
    home_dir: Path | None = None,
    daemon_health: dict[str, Any] | None = None,
    code_root: Path | None = None,
    use_daemon: bool = True,
) -> tuple[str, str]:
    rep = inspect_runtime_surface(paths, home_dir=home_dir, daemon_health=daemon_health,
                                  code_root=code_root, use_daemon=use_daemon)
    return str(rep["status"]), str(rep["detail"])
