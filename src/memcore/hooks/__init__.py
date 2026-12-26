"""Zero-heavy-dependency Hook CLI package."""

from __future__ import annotations

from memcore.hooks.cli import (
    WorkspaceContext,
    extract_workspace_context,
    handle_hook_event,
    main,
)

__all__ = [
    "WorkspaceContext",
    "extract_workspace_context",
    "handle_hook_event",
    "main",
]
