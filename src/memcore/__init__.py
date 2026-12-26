"""MemCore V4 local-first personal memory kernel."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from memcore.config import (
    INDEX_SCHEMA_VERSION,
    MODEL_TAG,
    PREFIX_TO_SOURCE_TYPE,
    RUNTIME_SCHEMA_VERSION,
    VaultPaths,
    load_config,
    resolve_vault_dir,
)

def __getattr__(name):
    if name == "__version__":
        from memcore.version import __version__
        return __version__
    raise AttributeError(name)


__all__ = [
    "__version__",
    "INDEX_SCHEMA_VERSION",
    "MODEL_TAG",
    "PREFIX_TO_SOURCE_TYPE",
    "RUNTIME_SCHEMA_VERSION",
    "VaultPaths",
    "load_config",
    "resolve_vault_dir",
]
