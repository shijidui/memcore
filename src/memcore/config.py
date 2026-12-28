"""Vault path resolution, TOML configuration loading, and core constants.

Pure Python stdlib (no numpy/onnxruntime/tokenizers) to keep hook startup <25ms.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memcore.timeutil import SHANGHAI_TZ, now_local_str as now_shanghai_str

MODEL_TAG = "bge-small-zh-v1.5-q8"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

INDEX_SCHEMA_VERSION = 2
RUNTIME_SCHEMA_VERSION = 1

PREFIX_TO_SOURCE_TYPE: dict[str, str] = {
    "agy": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "dsh": "dsh",
    "gemini": "gemini",
}

CLIENT_TO_PREFIX: dict[str, str] = {
    "antigravity": "agy",
    "agy": "agy",
    "claude": "claude",
    "codex": "codex",
    "dsh": "dsh",
    "gemini": "gemini",
}

HOOK_CAPABLE_CLIENTS: tuple[str, ...] = ("antigravity", "claude", "codex")

DEFAULT_CONFIG: dict[str, Any] = {
    "ingest": {"enabled": None, "sources": None, "start_after": "", "source_boundaries": {}},
    "llm": {
        "enabled": None, "base_url": "", "model": "",
        "api_key_env": "MEMCORE_API_KEY", "keychain_service": "",
    },
    "git": {"enabled": None, "auto_commit": True, "auto_push": True},
    "mcp": {"allow_forget": False, "allow_retracted_history": False},
    "vault": {
        "timezone_offset_hours": 8,
        "embed_model_tag": MODEL_TAG,
        "embed_model_dir": "",
        "query_prefix": QUERY_PREFIX,
        "embed_pooling": "cls",  # Only BGE-compatible ONNX CLS pooling is supported.
    },
    "locks": {
        "cli_timeout_sec": 2.0,
        "nightly_timeout_sec": 30.0,
    },
    "retrieval": {
        "top_k": 3,
        "daemon_timeout_sec": 0.25,
        "min_vec_sim": 0.42,
        "rrf_k": 60,
        "dedup_vec_thresh": 0.85,
        "dedup_jaccard_thresh": 0.65,
        "dedup_window_minutes": 30,
        "dedup_window_turns": 8,
    },
    "reranker": {
        "enabled": False,
        "model": "bge-reranker-base",
        "provider": "CPUExecutionProvider",
        "max_length": 256,
        "intra_threads": 4,
        "top_rerank": 6,
        "min_score": 0.25,
    },
    "doctor": {
        "recall_p95_warn_ms": 120.0,
        "fallback_rate_warn": 0.10,
        "stale_nightly_hours": 36.0,
    },
}


def source_type_from_key(source_key: str) -> str:
    """Map canonical source_key prefix (e.g. 'agy:...') to normalized source_type."""
    prefix = str(source_key or "").split(":", 1)[0].strip().lower()
    if not prefix:
        return "unknown"
    return PREFIX_TO_SOURCE_TYPE.get(prefix, prefix)


def prefix_from_client(client: str) -> str:
    """Map client name to canonical conversation_id prefix."""
    key = str(client or "").strip().lower()
    return CLIENT_TO_PREFIX.get(key, key or "unknown")


def resolve_vault_dir(vault_dir: Path | str | None = None) -> Path:
    """Explicit path, environment, source checkout, or ~/MemCore when installed."""
    if vault_dir is not None and str(vault_dir).strip():
        return Path(vault_dir).expanduser().resolve()

    for env_key in ("MEMCORE_VAULT", "PERSONAL_MEMORY_DIR"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return Path(raw).expanduser().resolve()

    repo_candidate = Path(__file__).resolve().parents[2]
    if (repo_candidate / "observations").is_dir() or (repo_candidate / "state").is_dir():
        return repo_candidate
    if (repo_candidate / "pyproject.toml").is_file() and (repo_candidate / "src" / "memcore").is_dir():
        return Path.cwd().resolve()
    return (Path.home() / "MemCore").resolve()


@dataclass(frozen=True)
class VaultPaths:
    """Canonical path layout for a MemCore Vault."""

    root: Path

    @classmethod
    def from_dir(cls, vault_dir: Path | str | None = None) -> VaultPaths:
        return cls(root=resolve_vault_dir(vault_dir))

    @property
    def observations_dir(self) -> Path:
        return self.root / "observations"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def index_dir(self) -> Path:
        return self.root / ".index"

    @property
    def index_db(self) -> Path:
        return self.index_dir / "index.sqlite"

    @property
    def index_rev_file(self) -> Path:
        return self.index_dir / "index.rev"

    @property
    def runtime_db(self) -> Path:
        return self.index_dir / "runtime.sqlite"

    @property
    def legacy_db(self) -> Path:
        return self.index_dir / "memory.sqlite"

    @property
    def write_lock_file(self) -> Path:
        return self.index_dir / "vault_write.lock"

    @property
    def sock_path(self) -> Path:
        return self.index_dir / "embed-daemon.sock"

    @property
    def models_dir(self) -> Path:
        return self.index_dir / "models"

    @property
    def embed_model_dir(self) -> Path:
        return self.models_dir / "bge-small-zh-v1.5"

    @property
    def cursors_snapshot(self) -> Path:
        return self.state_dir / "cursors.json"

    @property
    def ssot_rev_file(self) -> Path:
        return self.state_dir / "ssot.rev"

    @property
    def config_toml(self) -> Path:
        return self.state_dir / "memcore.toml"

    @property
    def config_resolved_json(self) -> Path:
        return self.state_dir / "memcore.resolved.json"

    @property
    def profile_md(self) -> Path:
        return self.root / "PROFILE.md"

    @property
    def working_md(self) -> Path:
        return self.root / "working.md"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_config(paths: VaultPaths | None = None, *, strict: bool = False) -> dict[str, Any]:
    """Load `state/memcore.toml` or resolved JSON if TOML is absent."""
    vp = paths or VaultPaths.from_dir()
    override: dict[str, Any] = {}
    try:
        if vp.config_toml.is_file():
            raw_toml = vp.config_toml.read_text(encoding="utf-8")
            loaded = tomllib.loads(raw_toml)
            if isinstance(loaded, dict):
                override = loaded
        elif vp.config_resolved_json.is_file():
            loaded = json.loads(vp.config_resolved_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                override = loaded
    except Exception:
        if strict:
            raise
        override = {}
    return _deep_merge(DEFAULT_CONFIG, override)


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically write bytes via temp file + fsync + chmod + os.replace."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and mode == 0o600:
        from memcore.platform.fs_acl import create_private_file
        return create_private_file(path, data)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    atomic_write_bytes(path, content.encode("utf-8"), mode=mode)


def _is_wal_sqlite(db_path: Path) -> bool:
    try:
        with db_path.open("rb") as f:
            hdr = f.read(20)
        return len(hdr) >= 20 and hdr[:16] == b"SQLite format 3\x00" and hdr[18:20] == b"\x02\x02"
    except OSError:
        return False


def connect_sqlite_ro(db_path: Path, timeout: float = 1.0, busy_ms: int = 500, *, immutable=False):
    """Open a WAL-safe read-only SQLite connection (handles Apple system libsqlite3 closed-WAL quirk)."""
    import sqlite3

    if not db_path.is_file():
        raise FileNotFoundError(db_path)
    resolved = db_path.resolve()
    if os.name == "posix":
        # Path.as_uri() imports urllib.request (including HTTP and SSL) on Python 3.14.
        from urllib.parse import quote_from_bytes

        uri = "file://" + quote_from_bytes(os.fsencode(resolved), safe="/")
    else:
        uri = resolved.as_uri()
    conn = None
    try:
        options = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        conn = sqlite3.connect(uri + options, uri=True, timeout=timeout)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.OperationalError as exc:
        if conn is not None:
            conn.close()
        msg = str(exc).lower()
        errname = getattr(exc, "sqlite_errorname", "")
        wal_open_err = (
            "wal" in msg
            or errname.startswith(("SQLITE_IOERR_SHM", "SQLITE_READONLY_CANT", "SQLITE_CANTOPEN"))
            or ("unable to open database file" in msg and os.access(db_path, os.R_OK) and _is_wal_sqlite(db_path))
        )
        if immutable or not db_path.is_file() or "locked" in msg or "busy" in msg or not wal_open_err:
            raise
        conn = sqlite3.connect(uri + "?mode=rw", uri=True, timeout=timeout)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute(f"PRAGMA busy_timeout={max(50, int(busy_ms))}")
    except Exception:
        conn.close()
        raise
    return conn
