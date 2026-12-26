"""Vault wall time. Keep each job's clock isolated, including nested calls."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import wraps

SHANGHAI_TZ = timezone(timedelta(hours=8))
_zone = ContextVar("vault_zone", default=SHANGHAI_TZ)


def resolve_vault_tz(cfg=None):
    if cfg is None:
        return _zone.get()
    value = cfg.get("vault", {}).get("timezone_offset_hours", 8)
    if value == "local":
        import os
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            if os.environ.get("TZ"):
                return ZoneInfo(os.environ["TZ"])
            with open("/etc/localtime", "rb") as f:
                return ZoneInfo.from_file(f)
        except (OSError, ValueError, ZoneInfoNotFoundError):
            return datetime.now().astimezone().tzinfo
    if type(value) not in (int, float) or not -24 < value < 24:
        raise ValueError("Invalid vault.timezone_offset_hours")
    return timezone(timedelta(hours=value))


def as_local(dt, cfg=None):
    zone = resolve_vault_tz(cfg)
    return dt.replace(tzinfo=zone) if dt.tzinfo is None else dt.astimezone(zone)


def parse_source_time(value, cfg=None):
    """Collectors receive UTC timestamps, sometimes with an explicit offset."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return as_local(dt, cfg)


def now_local(cfg=None):
    return datetime.now(resolve_vault_tz(cfg))


def now_local_str(cfg=None):
    return now_local(cfg).strftime("%Y-%m-%d %H:%M:%S")


def today_local_str(cfg=None):
    return now_local(cfg).date().isoformat()


def vault_clock(func):
    """Bind the entry point's VaultPaths or directory for legacy no-arg helpers."""
    names = func.__code__.co_varnames[:func.__code__.co_argcount]
    key = next(k for k in ("paths", "vault_dir", "profile_dir") if k in names)
    pos = names.index(key)

    @wraps(func)
    def scoped(*args, **kwargs):
        from memcore.config import VaultPaths, load_config
        value = args[pos] if len(args) > pos else kwargs.get(key)
        paths = value if isinstance(value, VaultPaths) else VaultPaths.from_dir(value)
        token = _zone.set(resolve_vault_tz(load_config(paths)))
        try:
            return func(*args, **kwargs)
        finally:
            _zone.reset(token)
    return scoped
