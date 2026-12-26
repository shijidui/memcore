"""Merge only the selected hook sections. Never return client configuration bodies."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from pathlib import Path

from memcore.config import atomic_write_bytes
from memcore.doctor_runtime import _matches_hook
from memcore.onboarding import SetupError
from memcore.ops.launchd import _preserve_venv_python, installed_runtime

CLIENTS = ("antigravity", "claude", "codex")
CODEX_GUIDE = [
    "重启 Codex，在客户端确认两个 Hook 命令并授权，核对 config.toml 的 [hooks.state] 已启用。",
    "避免双重记忆，确认 features.memories=false 和 memories.use_memories=false。",
    "新建会话核对 SessionStart 回执，发起一次已知事实查询，核对 UserPromptSubmit 回执及实际召回内容。",
]


def hook_command(vault_dir, client, event, python_bin=None, installed=None):
    vault = Path(vault_dir).expanduser().resolve()
    script = vault / "bin" / "agent_hook.py"
    isolated = installed_runtime(installed)
    args = [_preserve_venv_python(python_bin), *(["-I"] if isolated else []), "-B"]
    if not isolated and script.is_file():
        args.append(str(script))
    else:
        args += ["-m", "memcore.cli", "hook", "--vault", str(vault)]
    args += ["--client", client, "--event", event]
    if os.name == "nt":
        if any(any(c in value for c in '%!\n\r"') for value in args):
            raise SetupError("Unsafe Windows hook path")
        cmd = " ".join('"' + value + '"' if any(c in value for c in "&|^<>()") else
                       subprocess.list2cmdline([value]) for value in args)
    else:
        cmd = shlex.join(args)
    if not _matches_hook(cmd, vault, client, event):
        raise SetupError("Hook interpreter or arguments do not match the runtime contract")
    return cmd


def render_mcp_snippet(vault_dir, python_bin=None, installed=None):
    args = ["-I"] if installed_runtime(installed) else []
    args += ["-B", "-m", "memcore.cli", "mcp", "--vault", str(Path(vault_dir).expanduser().resolve())]
    return {"mcpServers": {"memcore": {"command": _preserve_venv_python(python_bin), "args": args}}}


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise SetupError("Duplicate JSON keys in client settings")
    return result


def _invalid(_):
    raise SetupError("Invalid number in client settings")


def _section(data, key, update):
    """Splice one top-level value, leaving unrelated bytes and number spelling intact."""
    text = (data if data is not None else b"{}").decode("utf-8")
    decoder = json.JSONDecoder(object_pairs_hook=_object, parse_constant=_invalid)
    if not isinstance(decoder.decode(text), dict):
        raise SetupError("Expected a JSON object")
    pos = text.index("{") + 1
    first = True
    while True:
        pos += len(text[pos:]) - len(text[pos:].lstrip())
        if text[pos] == "}":
            value = json.dumps(update({}), ensure_ascii=False, indent=2)
            return (text[:pos] + ("" if first else ",") + json.dumps(key) + ": " + value + text[pos:]).encode()
        if not first:
            pos += 1
            pos += len(text[pos:]) - len(text[pos:].lstrip())
        name, end = decoder.raw_decode(text, pos)
        pos = text.index(":", end) + 1
        pos += len(text[pos:]) - len(text[pos:].lstrip())
        item, end = decoder.raw_decode(text, pos)
        if name == key:
            if not isinstance(item, dict):
                raise SetupError("Invalid hook section")
            updated = json.dumps(update(item), ensure_ascii=False, indent=2, allow_nan=False)
            return (text[:pos] + updated + text[end:]).encode()
        pos, first = end, False


def _merge(section, client, vault, python_bin, installed):
    agy = client == "antigravity"
    for event, timeout in (("SessionStart", 5), ("PreInvocation" if agy else "UserPromptSubmit", 2)):
        command = hook_command(vault, client, event, python_bin, installed)
        entry = dict(type="command", command=command, timeout=timeout)
        groups = section.setdefault(event, [])
        if not isinstance(groups, list):
            raise SetupError("Expected a list of hook groups")
        found = False
        for group in groups:
            if not isinstance(group, dict):
                raise SetupError("Invalid hook group")
            entries = [group] if agy or "command" in group else group.get("hooks", [])
            if not isinstance(entries, list):
                raise SetupError("Invalid nested hooks")
            for old in entries:
                if isinstance(old, dict) and isinstance(old.get("command"), str) and _matches_hook(
                    old["command"], vault, client, event
                ):
                    old.update(entry)
                    found = True
        if not found:
            groups.append(entry if agy else {"hooks": [entry]})
    return section


def _read(path):
    if path.resolve() != path:
        raise SetupError("Refusing linked client settings")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _digest(data):
    return hashlib.sha256(data).digest() if data is not None else None


def _commit(before, after, verify):
    digests = {path: _digest(data) for path, data in before.items()}
    created, written = [], []
    try:
        for path, data in after.items():
            if path.resolve() != path:
                raise SetupError("Refusing linked client settings")
            for directory in reversed(path.parents):
                if not directory.exists():
                    directory.mkdir(mode=0o700)
                    created.append(directory)
            if _digest(_read(path)) != digests[path]:
                raise SetupError("Client settings changed during installation")
            if data == before[path]:
                continue
            written.append(path)
            atomic_write_bytes(path, data)
        if verify:
            verify()
        if any(_digest(_read(p)) != _digest(data) for p, data in after.items()):
            raise SetupError("Concurrent client edit detected")
    except BaseException:
        conflicts = False
        for path in reversed(written):
            try:
                current = _read(path)
                if current == before[path]:
                    continue
                if current != after[path]:
                    conflicts = True  # Never erase a later edit.
                elif before[path] is None:
                    path.unlink()
                else:
                    atomic_write_bytes(path, before[path])
            except (OSError, ValueError, RuntimeError):
                conflicts = True
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                pass
        if conflicts:
            raise SetupError("Rollback incomplete. Inspect concurrent client edits") from None
        raise


def install_clients(vault_dir, clients=CLIENTS, *, home_dir: Path | None = None, python_bin=None,
                    installed=None, dry_run=False, templates=None, verify=None):
    vault = Path(vault_dir).expanduser().resolve()
    home = (home_dir or Path.home()).expanduser().resolve()
    plugin = home / ".gemini/config/plugins/memcore"
    files = {"antigravity": plugin / "hooks.json", "claude": home / ".claude/settings.json",
             "codex": home / ".codex/hooks.json"}
    if any(client not in CLIENTS for client in clients):
        raise SetupError("Unknown hook client")
    targets = [files[c] for c in clients]
    metadata = plugin / "plugin.json"
    if "antigravity" in clients:
        targets.insert(0, metadata)
    templates = templates or {}
    before = {path: _read(path) for path in [*targets, *templates]}
    after = {}
    if metadata in targets:
        raw = before[metadata]
        if raw is not None and not isinstance(json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid), dict):
            raise SetupError("Invalid plugin metadata")
        after[metadata] = raw if raw is not None else b'{"name":"memcore","version":"1.0.0"}\n'
    for client in clients:
        path = files[client]
        key = "memcore" if client == "antigravity" else "hooks"
        after[path] = _section(before[path], key, lambda section: _merge(section, client, vault, python_bin, installed))
    after.update(templates)
    if not dry_run:
        _commit(before, after, verify)
    elif verify:
        verify()
    return {"files": [str(p) for p in targets], "changed": [str(p) for p in after if before[p] != after[p]],
            "codex_checklist": CODEX_GUIDE if "codex" in clients else []}
