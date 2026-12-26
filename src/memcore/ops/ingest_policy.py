"""Validate both grants together. A broken configuration grants neither capability."""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

from memcore.config import PREFIX_TO_SOURCE_TYPE, VaultPaths, load_config

DEFAULT_API_BASE = "https://api.deepseek.com"


@dataclass(frozen=True)
class IngestPolicy:
    enabled: bool
    sources: tuple[str, ...] | None = None
    default_start_after_ts: float | None = None
    source_start_after_ts: dict[str, float] = field(default_factory=dict)
    valid: bool = True

    def boundaries(self, sources, *, ignore_ingest_disabled, start_after_override, source_boundaries_override):
        """One-off imports supply their own source list. Per-source overrides win."""
        requested = {s.strip().lower() for s in sources.split(",") if s.strip()}
        if not ignore_ingest_disabled and self.sources is not None:
            requested.intersection_update(self.sources)
        default = self.default_start_after_ts if start_after_override is None else start_after_override
        limits = dict(self.source_start_after_ts) if start_after_override is None else {}
        limits.update(source_boundaries_override or {})
        if limits.keys() - PREFIX_TO_SOURCE_TYPE.keys():
            raise ValueError("Unknown import source")
        timestamps = list(limits.values())
        if default is not None:
            timestamps.append(default)
        for ts in timestamps:
            if type(ts) not in (float, int) or not math.isfinite(ts):
                raise ValueError("Invalid import boundary")
        return {name: limits.get(name, default) for name in requested}


@dataclass(frozen=True)
class LLMPolicy:
    enabled: bool
    legacy_fallback: bool
    base_url: str = ""
    model: str = ""
    api_key_env: str = ""
    keychain_service: str = ""

    def provider_options(self, base_url: str, model: str) -> dict | None:
        if not self.enabled:
            return None
        if self.legacy_fallback:
            url = base_url or os.environ.get("MEMCORE_API_BASE") or os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_API_BASE
            name = model or os.environ.get("MEMCORE_MODEL") or os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat"
            return dict(base_url=url.strip(), model=name)
        url, name = (base_url or self.base_url).strip(), (model or self.model).strip()
        if not name or not _valid_endpoint(url):
            return None
        return dict(base_url=url, model=name, api_key_env=self.api_key_env,
                    keychain_service=self.keychain_service, legacy_fallback=False)


def _valid_endpoint(url):
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
                and parts.username is None and not parts.query and not parts.fragment)
    except ValueError:
        return False


def _epoch(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-?\d{2}-?\d{2}[Tt ]\d{2}(?::?\d{2}(?::?\d{2})?)?(?:[.,]\d+)?"
        r"(?:Z|[+-]\d{2}(?::?[0-5]\d)?)", value
    ):
        raise ValueError("Expected ISO timestamp with timezone")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("Authorization timestamp must include timezone")
    return dt.timestamp()


def resolve_policies(paths: VaultPaths) -> tuple[IngestPolicy, LLMPolicy]:
    """Use one config snapshot for both grants, including revalidation before sending."""
    try:
        # A directory or dangling link in place of the file is not a legacy vault.
        if not paths.config_toml.is_file():
            try:
                paths.config_toml.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Invalid config file")
        cfg = load_config(paths, strict=True)
        ingest, llm = cfg["ingest"], cfg["llm"]
        for section in (ingest, llm):
            if not isinstance(section, dict) or (section["enabled"] is not None and type(section["enabled"]) is not bool):
                raise ValueError("Invalid grant")
        sources = ingest["sources"]
        if sources is not None:
            if not isinstance(sources, list) or any(
                not isinstance(s, str) or s not in PREFIX_TO_SOURCE_TYPE for s in sources
            ):
                raise ValueError("Invalid sources")
            sources = tuple(sources)
        start = ingest["start_after"]
        default = None if start == "" else _epoch(start)
        boundaries = ingest["source_boundaries"]
        if not isinstance(boundaries, dict) or boundaries.keys() - PREFIX_TO_SOURCE_TYPE.keys():
            raise ValueError("Invalid source boundaries")
        limits = {key: _epoch(value) for key, value in boundaries.items()}
        options = {}
        for key in ("base_url", "model", "api_key_env", "keychain_service"):
            value = llm[key]
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("Invalid provider setting")
            options[key] = value.strip()
        if options["base_url"] and not _valid_endpoint(options["base_url"]):
            raise ValueError("Invalid endpoint")
        return (IngestPolicy(ingest["enabled"] is not False, sources, default, limits),
                LLMPolicy(llm["enabled"] is not False, llm["enabled"] is None, **options))
    except (OSError, ValueError, OverflowError, RecursionError):
        return IngestPolicy(False, (), valid=False), LLMPolicy(False, False)


def resolve_ingest_policy(paths: VaultPaths) -> IngestPolicy:
    return resolve_policies(paths)[0]


def resolve_llm_policy(paths: VaultPaths) -> LLMPolicy:
    return resolve_policies(paths)[1]
