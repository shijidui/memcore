"""Local approvals for single-file Python adapters. Never discover code via vault config."""
from __future__ import annotations

from memcore.platform.fs_acl import check_private, is_link

import hashlib
import json
import sys
from pathlib import Path
from types import ModuleType


class ApprovalError(ValueError):
    pass


def _binding(name, source, entry, digest):
    payload = json.dumps([name, str(source), entry, digest], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def approval_record(name: str, source: Path, entry: str) -> dict:
    """Build a record for local review. Never called by the loader or saved automatically."""
    source = source.resolve(strict=True)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    return dict(source=str(source), entry=entry, sha256=digest,
                entry_sha256=_binding(name, source, entry, digest))


def read_approvals(paths):
    path = paths.index_dir / "trusted_adapters.json"
    if path.is_symlink() or (paths.index_dir.exists() and is_link(paths.index_dir)):
        raise ApprovalError("unsafe_trust_path")
    if not path.exists():
        return {}
    if not path.is_file() or check_private(path)[0] != "PASS":
        raise ApprovalError("unsafe_trust_file")
    if (paths.root / ".git").exists():
        # Even a force-added approval file must not authorize code on another checkout.
        import subprocess
        proc = subprocess.run(["git", "-C", str(paths.root), "ls-files", "--", ".index/trusted_adapters.json"],
                              capture_output=True, timeout=1)
        if proc.returncode or proc.stdout:
            raise ApprovalError("nonlocal_trust_file")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ApprovalError("invalid_trust_file")
    return data


def approved_class(name, record):
    if not record:
        raise ApprovalError("not_approved")
    path = Path(record["source"])
    entry = record["entry"]
    digest = record["sha256"]
    if _binding(name, path, entry, digest) != record.get("entry_sha256"):
        raise ApprovalError("entry_drift")
    module, sep, symbol = entry.rpartition(":")
    if not sep or not symbol.isidentifier() or path.suffix != ".py" or not path.is_absolute():
        raise ApprovalError("invalid_entry")
    if module != str(path):
        parts = module.split(".")
        if not all(p.isidentifier() for p in parts) or path.parts[-len(parts):] != tuple(parts[:-1] + [parts[-1]+".py"]):
            raise ApprovalError("source_mismatch")
    if not path.is_file() or path.resolve() != path:
        raise ApprovalError("source_missing")
    code = path.read_bytes()
    if hashlib.sha256(code).hexdigest() != digest:
        raise ApprovalError("content_drift")
    # Execute the exact bytes checked above, without sys.path lookup, parent package
    # initialization, stale pyc files or a second read of the plugin path.
    key = "_memcore_adapter_" + record["entry_sha256"]
    loaded = ModuleType(key)
    loaded.__file__ = str(path)
    sys.modules[key] = loaded
    try:
        exec(compile(code, str(path), "exec", dont_inherit=True), loaded.__dict__)
        cls = vars(loaded)[symbol]
        if not isinstance(cls, type) or cls.__module__ != key:
            raise ApprovalError("invalid_class")
        return cls
    finally:
        sys.modules.pop(key, None)
