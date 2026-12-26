"""Public vault error codes shared by client transports."""

from memcore.ops.tx_git import ConflictError
from memcore.storage.locks import FileDriftError


class PolicyError(Exception):
    pass


def error_code(exc: Exception) -> str:
    """Stable public codes only. Never serialize exception details or vault paths."""
    if isinstance(exc, ConflictError):
        return exc.code
    if isinstance(exc, PolicyError):
        return str(exc)
    if isinstance(exc, FileDriftError):
        return "draft_conflict"
    if isinstance(exc, (KeyError, FileNotFoundError)):
        return "not_found"
    if isinstance(exc, TimeoutError):
        return "vault_busy"
    if isinstance(exc, ValueError):
        return "invalid_data"
    return "operation_failed"
