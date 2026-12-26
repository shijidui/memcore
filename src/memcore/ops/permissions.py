"""Least-privilege Vault permissions (`0700` dirs / `0600` sensitive files) & doctor check."""

from __future__ import annotations

from memcore.platform.fs_acl import check_private, is_link, restrict_private
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths

SENSITIVE_SUFFIXES = frozenset({".md", ".json", ".jsonl", ".toml", ".rev", ".sqlite", ".db", ".lock"})


def _sensitive_dirs(paths: VaultPaths) -> list[Path]:
    dirs = [paths.root, paths.observations_dir, paths.state_dir, paths.root / "life", paths.index_dir]
    return [d for d in dirs if d.is_dir()]


def _sensitive_files(paths: VaultPaths) -> list[Path]:
    files: list[Path] = []
    for top_f in (paths.profile_md, paths.working_md):
        if top_f.is_file():
            files.append(top_f)
    for sub in (paths.observations_dir, paths.state_dir, paths.root / "life", paths.index_dir):
        if not sub.is_dir() or is_link(sub):
            continue
        for item in sorted(sub.iterdir()):
            if item.is_file() and (
                item.suffix.lower() in SENSITIVE_SUFFIXES
                or item.name.endswith((".sqlite-wal", ".sqlite-shm", ".sqlite-journal"))
            ):
                files.append(item)
    return files


def enforce_vault_permissions(paths: VaultPaths) -> dict[str, Any]:
    result = {"dirs_fixed": 0, "files_fixed": 0, "errors": []}
    for key, items in (("dirs_fixed", _sensitive_dirs(paths)), ("files_fixed", _sensitive_files(paths))):
        for path in items:
            if check_private(path)[0] == "PASS":
                continue
            try:
                restrict_private(path)
                result[key] += 1
            except (OSError, KeyError, AttributeError) as exc:
                result["errors"].append(f"{path.relative_to(paths.root)} ({type(exc).__name__})")
    return result


def check_vault_permissions(paths: VaultPaths) -> tuple[str, str]:
    issues = []
    status = "PASS"
    for path in _sensitive_dirs(paths):
        state, detail = check_private(path)
        if state != "PASS":
            issues.append(f"{path.relative_to(paths.root)} ({detail})")
            if status != "FAIL":
                status = state
    for path in _sensitive_files(paths):
        state, detail = check_private(path, allow_inherited_from_private_parent=True)
        if state != "PASS":
            issues.append(f"{path.relative_to(paths.root)} ({detail})")
            if status != "FAIL":
                status = state
    if issues:
        return status, f"permission issues ({len(issues)}): " + ", ".join(issues[:5])
    return "PASS", "vault directories and sensitive files verified private"
