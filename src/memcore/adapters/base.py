"""Standard ExternalStateAdapter protocol & config-driven loader (pure stdlib)."""

from __future__ import annotations

import re
from typing import Any, Protocol, runtime_checkable

from memcore.config import VaultPaths, load_config


@runtime_checkable
class ExternalStateAdapter(Protocol):
    """Decoupled external structured state protocol (e.g. issue tracker, calendar)."""

    name: str

    def render_session_widget(self, max_chars: int = 1200) -> str:
        """Render compact read-only snapshot for SessionStart context injection."""
        ...

    def list_known_items(self) -> list[dict[str, Any]]:
        """Return structured active items from the external source."""
        ...

    def validate_structured_hints(self, hints: list[dict[str, Any]]) -> list[str]:
        """Validate zero-mutation sync hints against external ground truth."""
        ...

    def restore_from_snapshot(self) -> dict[str, Any]:
        """Restore external database from text snapshot if missing (disaster recovery)."""
        ...


def _declarations(raw):
    if isinstance(raw, dict):
        yield from raw.items()
    elif isinstance(raw, list):
        for item in raw:
            yield (item.get("name"), item) if isinstance(item, dict) else (None, None)
    elif raw is not None:
        yield None, None


def _data_config(paths, data):
    result = {}
    for key, value in data.items():
        if key in ("name", "enabled"):
            continue
        if key not in ("snapshot_path", "data_path", "db_path") or not isinstance(value, str):
            raise ValueError("Only data paths may be configured")
        path = (paths.root / value).resolve()
        if (not path.is_relative_to(paths.root) or path.suffix not in (".json", ".jsonl", ".sqlite", ".db", ".csv")
                or any(part.startswith(".") for part in path.relative_to(paths.root).parts)):
            raise ValueError("Invalid adapter data path")
        result[key] = path
    return result


def load_adapters_checked(paths: VaultPaths, cfg: dict[str, Any] | None = None):
    """Return mounted adapters and non-sensitive structured errors, one attempt per name."""
    from memcore.adapters.trust import ApprovalError, approved_class, read_approvals

    raw = (load_config(paths) if cfg is None else cfg).get("adapters")
    adapters, errors, seen = [], [], set()
    approvals = None
    for raw_name, entry in _declarations(raw):
        name = str(raw_name or "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
            errors.append(dict(name="?", error="invalid_declaration"))
            continue
        if name in seen:
            errors.append(dict(name=name, error="duplicate_declaration"))
            continue
        seen.add(name)
        stage = "invalid_declaration"
        try:
            if not isinstance(entry, dict) or type(entry.get("enabled", True)) is not bool:
                raise ValueError
            if not entry.get("enabled", True):
                continue
            config = _data_config(paths, entry)
            stage = "invalid_trust_file"
            if approvals is None:
                approvals = read_approvals(paths)
            stage = "import_failed"
            cls = approved_class(name, approvals.get(name))
            stage = "init_failed"
            adapter = cls(paths=paths, config=config)
            methods = ("render_session_widget", "list_known_items", "validate_structured_hints",
                       "restore_from_snapshot")
            if (not isinstance(adapter, ExternalStateAdapter) or adapter.name != name
                    or not all(callable(getattr(adapter, m)) for m in methods)):
                raise TypeError("Adapter protocol mismatch")
            adapters.append(adapter)
        except ApprovalError as exc:
            errors.append(dict(name=name, error=str(exc)))
        except (Exception, SystemExit):
            errors.append(dict(name=name, error=stage))

    return adapters, errors


def load_adapters(paths: VaultPaths, cfg: dict[str, Any] | None = None) -> list[ExternalStateAdapter]:
    return load_adapters_checked(paths, cfg)[0]
