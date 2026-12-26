"""Embedding contract shared by the daemon, index writer and nightly ingestion."""
from __future__ import annotations

from memcore.platform.ipc import endpoint_exists

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from memcore.config import load_config, connect_sqlite_ro


class ModelMismatch(RuntimeError):
    pass


class Identity(NamedTuple):
    tag: str
    fingerprint: str


def model_dir(paths, cfg, override=None):
    if override:
        return Path(override).expanduser().resolve()
    value = cfg["vault"]["embed_model_dir"]
    return (paths.root / Path(value).expanduser()).resolve() if value else paths.embed_model_dir


def reranker_dir(paths, cfg):
    rr = cfg["reranker"]
    if rr.get("enabled") is not True:
        return None
    value = rr.get("model_dir") or rr["model"]
    base = paths.root if rr.get("model_dir") else paths.index_dir / "models"
    folder = base / Path(value).expanduser()
    candidates = ("onnx/model_quantized.onnx", "model_quantized.onnx", "onnx/model.onnx", "model.onnx")
    if (folder / "tokenizer.json").is_file() and any((folder / n).is_file() for n in candidates):
        return folder
    return None


@lru_cache(maxsize=16)
def _digest(path, stamp):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(part)
    return hasher.hexdigest()


def fingerprint(folder, prefix, pooling):
    if pooling != "cls":
        raise ValueError("Only BGE ONNX cls pooling is supported")
    parts = [prefix, pooling]
    for name in ("model_quantized.onnx", "tokenizer.json"):
        path = folder / name
        st = path.stat()
        parts.append(_digest(path, (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)))
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def disk_identity(paths, override=None, tag=None):
    cfg = load_config(paths)
    v = cfg["vault"]
    folder = model_dir(paths, cfg, override)
    fp = ""
    if folder.exists() or v["embed_model_dir"] or override:
        fp = fingerprint(folder, v["query_prefix"], v["embed_pooling"])
    elif v["embed_pooling"] != "cls":
        raise ValueError("Unsupported embedding pooling")
    return Identity(tag or v["embed_model_tag"], fp)


def response_identity(response):
    tag = response.get("model_tag") or response.get("model")
    fp = response.get("model_fingerprint")
    if not tag or not fp or not isinstance(tag, str) or not isinstance(fp, str):
        raise ModelMismatch("Missing daemon model identity")
    return Identity(tag, fp)


def index_identity(conn):
    meta = dict(conn.execute("SELECT key,value FROM meta WHERE key IN "
                             "('embed_model_tag', 'embed_model_fingerprint')"))
    return Identity(meta.get("embed_model_tag", ""), meta.get("embed_model_fingerprint", ""))


def require_match(stored, current):
    # Old same-tag indices predate fingerprints. Bind on first verified sync.
    if stored.tag != current.tag or (stored.fingerprint and stored.fingerprint != current.fingerprint):
        raise ModelMismatch("Embedding identity changed. Reload daemon and rebuild index")


def resolve_identity(paths, use_daemon, sock=None, tag=None, expected=None):
    from memcore.retrieval.client import health_via_daemon
    try:
        current = disk_identity(paths, tag=tag)
    except (OSError, ValueError) as exc:
        raise ModelMismatch("Cannot verify configured embedding files or pooling") from exc
    if use_daemon:
        health = health_via_daemon(sock or paths.sock_path, timeout=3)
        if health:
            actual = response_identity(health)
            require_match(current, actual)
            current = actual
        elif expected or endpoint_exists(sock or paths.sock_path):
            raise ModelMismatch("Embedding daemon unavailable during batch")
    if expected:
        require_match(expected, current)
    return current


def guard_ingest(paths, use_daemon, sock=None, expected=None):
    if not use_daemon and not expected:
        return None
    current = resolve_identity(paths, use_daemon, sock, expected=expected)
    if paths.index_db.is_file():
        conn = connect_sqlite_ro(paths.index_db)
        try:
            require_match(index_identity(conn), current)
        finally:
            conn.close()
    return current if current.fingerprint else None
