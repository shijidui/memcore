"""Pluggable external state adapters (zero heavy ML dependencies)."""

from __future__ import annotations

from memcore.adapters.base import ExternalStateAdapter, load_adapters, load_adapters_checked

__all__ = ["ExternalStateAdapter", "load_adapters", "load_adapters_checked"]
