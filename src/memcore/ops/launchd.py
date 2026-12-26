"""Dynamic, zero-hardcoded-path macOS `launchd` plist generator (`StartInterval=3600` nightly + daemon)."""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path
from typing import Any

import memcore
from memcore.config import VaultPaths


def _preserve_venv_python(python_bin: Path | str | None) -> str:
    raw = Path(python_bin).expanduser() if python_bin else Path(sys.executable)
    return os.path.abspath(str(raw))


def installed_runtime(installed: bool | None = None) -> bool:
    if installed is not None:
        return installed
    return bool(memcore.__file__ and {"site-packages", "dist-packages"} & set(Path(memcore.__file__).resolve().parts))


def _build_env_vars(paths: VaultPaths, installed: bool | None = None) -> dict[str, str]:
    env_vars = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "MEMCORE_VAULT": str(paths.root),
    }
    if installed_runtime(installed):
        return env_vars
    vault_src = paths.root / "src"
    pkg_src = Path(__file__).resolve().parents[2]
    if (vault_src / "memcore").is_dir():
        env_vars["PYTHONPATH"] = str(vault_src)
    elif (pkg_src / "memcore").is_dir():
        env_vars["PYTHONPATH"] = str(pkg_src)
    return env_vars


def build_nightly_plist(
    vault_dir: Path | str,
    python_bin: Path | str | None = None,
    label: str = "io.memcore.nightly",
    interval_sec: int = 3600,
    log_dir: Path | str | None = None,
    extra_args: list[str] | None = None,
    installed: bool | None = None,
) -> dict[str, Any]:
    """Trigger at 23:30 local time and periodically check for missed runs."""
    paths = VaultPaths.from_dir(vault_dir)
    py = _preserve_venv_python(python_bin)
    logs = Path(log_dir).expanduser().resolve() if log_dir else (paths.index_dir / "logs")
    log_file = logs / "nightly.log"

    prog_args = [
        py,
        *(["-I"] if installed_runtime(installed) else []),
        "-B",
        "-m",
        "memcore.cli",
        "nightly",
        "--vault",
        str(paths.root),
        "--hourly-check",
        "--log-file",
        str(log_file),
        *(extra_args or []),
    ]
    return {
        "Label": label,
        "ProgramArguments": prog_args,
        "StartCalendarInterval": {"Hour": 23, "Minute": 30},
        "StartInterval": max(300, int(interval_sec)),
        "WorkingDirectory": str(paths.root),
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(logs / "nightly.err.log"),
        "EnvironmentVariables": _build_env_vars(paths, installed),
        "ProcessType": "Background",
        "RunAtLoad": False,
    }


def build_daemon_plist(
    vault_dir: Path | str,
    python_bin: Path | str | None = None,
    model_dir: Path | str | None = None,
    label: str = "io.memcore.embed-daemon",
    log_dir: Path | str | None = None,
    installed: bool | None = None,
) -> dict[str, Any]:
    """Build macOS launchd plist dict for KeepAlive local ONNX embedding daemon."""
    paths = VaultPaths.from_dir(vault_dir)
    py = _preserve_venv_python(python_bin)
    logs = Path(log_dir).expanduser().resolve() if log_dir else (paths.index_dir / "logs")
    from memcore.config import load_config
    from memcore import model_identity as models
    config = load_config(paths)
    eff_model = models.model_dir(paths, config, model_dir)
    rr = models.reranker_dir(paths, config)

    return {
        "Label": label,
        "ProgramArguments": [
            py,
            *(["-I"] if installed_runtime(installed) else []),
            "-B",
            "-m",
            "memcore.cli",
            "daemon",
            "--vault",
            str(paths.root),
            "--model-dir",
            str(eff_model),
            "--sock",
            str(paths.sock_path),
            *(["--reranker-dir", str(rr)] if rr else []),
        ],
        "KeepAlive": True,
        "RunAtLoad": True,
        "WorkingDirectory": str(paths.root),
        "StandardOutPath": str(logs / "embed-daemon.log"),
        "StandardErrorPath": str(logs / "embed-daemon.err.log"),
        "EnvironmentVariables": _build_env_vars(paths, installed),
        "ProcessType": "Interactive",
    }


def plist_to_xml(plist_dict: dict[str, Any]) -> str:
    return plistlib.dumps(plist_dict, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def render_launchd_plists(
    vault_dir: Path | str,
    python_bin: Path | str | None = None,
    model_dir: Path | str | None = None,
    interval_sec: int = 3600,
    target: str = "all",
    installed: bool | None = None,
) -> str:
    """Render XML preview for `memcore launchd --print` without touching ~/Library/LaunchAgents."""
    blocks: list[str] = []
    if target in ("all", "nightly"):
        xml_n = plist_to_xml(build_nightly_plist(vault_dir, python_bin=python_bin, interval_sec=interval_sec, installed=installed))
        blocks.append(xml_n.strip() + "\n<!-- io.memcore.nightly.plist -->")
    if target in ("all", "daemon"):
        xml_d = plist_to_xml(build_daemon_plist(vault_dir, python_bin=python_bin, model_dir=model_dir, installed=installed))
        blocks.append(xml_d.strip() + "\n<!-- io.memcore.embed-daemon.plist -->")
    return "\n\n".join(blocks) + "\n"
