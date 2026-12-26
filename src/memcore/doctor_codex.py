"""Read-only Codex `[hooks.state]` trust and dual-memory conflict diagnostics.

Security invariant:
  ONLY inspects `[hooks.state]` key names & `enabled` booleans, `[features].memories`,
  and `[memories].use_memories / generate_memories`. Never reads or logs credentials.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any


def _camel_to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _find_memcore_codex_hook_suffixes(hooks_json_path: Path) -> list[str]:
    data = json.loads(hooks_json_path.read_text(encoding="utf-8"))
    hooks_map = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks_map, dict):
        return []
    suffixes: list[str] = []
    for event_name, groups in hooks_map.items():
        if not isinstance(groups, list):
            continue
        snake_ev = _camel_to_snake(str(event_name))
        for gi, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for hi, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                cmd = str(entry.get("command") or "")
                if "agent_hook.py" in cmd or "memcore" in cmd:
                    suffixes.append(f"{snake_ev}:{gi}:{hi}")
    return suffixes


def inspect_codex_config_safe(config_toml_path: Path) -> dict[str, Any]:
    """Safely extract ONLY hook-state trust booleans and memory feature flags."""
    raw = tomllib.loads(config_toml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"error": "invalid_toml_root"}

    hook_enabled: dict[str, bool] = {}
    hooks_sec = raw.get("hooks")
    if isinstance(hooks_sec, dict):
        state_sec = hooks_sec.get("state")
        if isinstance(state_sec, dict):
            for key, val in state_sec.items():
                if isinstance(val, dict):
                    hook_enabled[str(key)] = bool(val.get("enabled", False))

    features_sec = raw.get("features")
    features_memories = (
        bool(features_sec["memories"])
        if isinstance(features_sec, dict) and "memories" in features_sec
        else None
    )

    memories_sec = raw.get("memories")
    use_memories = (
        bool(memories_sec["use_memories"])
        if isinstance(memories_sec, dict) and "use_memories" in memories_sec
        else None
    )
    gen_memories = (
        bool(memories_sec["generate_memories"])
        if isinstance(memories_sec, dict) and "generate_memories" in memories_sec
        else None
    )

    return {
        "hook_enabled": hook_enabled,
        "features_memories": features_memories,
        "use_memories": use_memories,
        "generate_memories": gen_memories,
    }


def check_codex_hooks_trust(codex_dir: Path | None = None) -> tuple[str, str]:
    """Diagnose Codex hook registration, `[hooks.state]` trust, and native memory conflict."""
    base = codex_dir or (Path.home() / ".codex")
    hooks_json = base / "hooks.json"
    config_toml = base / "config.toml"

    if not hooks_json.is_file():
        return "WARN", f"codex hooks.json missing ({hooks_json})"
    try:
        expected_suffixes = _find_memcore_codex_hook_suffixes(hooks_json)
    except Exception as exc:
        return "WARN", f"codex hooks.json parse error: {type(exc).__name__}"

    if not expected_suffixes:
        return "WARN", "no memcore/agent_hook entries found in codex hooks.json"

    if not config_toml.is_file():
        return "WARN", f"codex config.toml missing; untrusted hooks={','.join(expected_suffixes)}"

    try:
        info = inspect_codex_config_safe(config_toml)
    except Exception as exc:
        return "WARN", f"codex config.toml parse error: {type(exc).__name__}"

    if "error" in info:
        return "WARN", f"codex config.toml check skipped: {info['error']}"

    hook_enabled: dict[str, bool] = info["hook_enabled"]
    untrusted: list[str] = []
    for suf in expected_suffixes:
        matched = [enabled for k, enabled in hook_enabled.items() if k.endswith(f":{suf}")]
        if not matched or not any(matched):
            untrusted.append(suf)

    fm, um, gm = info["features_memories"], info["use_memories"], info["generate_memories"]
    if fm is False:
        dual_mem_conflict = False
    elif fm is True:
        dual_mem_conflict = (um is not False) or (gm is not False)
    else:
        dual_mem_conflict = bool(um is True or gm is True)

    issues: list[str] = []
    if untrusted:
        issues.append(
            f"untrusted hooks in [hooks.state]: {','.join(untrusted)} "
            "(authorize inside Codex client)"
        )
    if dual_mem_conflict:
        issues.append(
            "dual-memory conflict: Codex native memories enabled "
            "(features.memories/use_memories=true)"
        )

    if issues:
        return "WARN", "; ".join(issues)
    return "PASS", f"trusted={len(expected_suffixes)} hooks, native memories disabled"
