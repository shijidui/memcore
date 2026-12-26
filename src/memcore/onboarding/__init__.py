"""Explicit, local-first setup commands."""
import argparse
import json
import sqlite3
from pathlib import Path

from memcore.config import PREFIX_TO_SOURCE_TYPE


class SetupError(ValueError):
    """Only use fixed, non-sensitive descriptions for user-visible errors."""


def sources(value, *, required=True):
    if not value.strip() and not required:
        return []
    names = list(dict.fromkeys(s.strip().lower() for s in value.split(",")))
    if any(s not in PREFIX_TO_SOURCE_TYPE for s in names):
        raise SetupError("Expected one or more of agy,claude,codex,dsh,gemini")
    return names


def parser(command, description):
    p = argparse.ArgumentParser(prog=f"memcore {command}", description=description, allow_abbrev=False)
    p.add_argument("--vault", type=Path, required=True)
    p.add_argument("--json", action="store_true", help="Compact JSON without interactive prompts")
    return p


def execute(args, run):
    try:
        result = run(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, EOFError) as exc:
        result = dict(ok=False, status="error", reason=str(exc) if isinstance(exc, SetupError) else type(exc).__name__)
    print(json.dumps(result, ensure_ascii=args.json, indent=None if args.json else 2))
    return 0 if result["ok"] else 1
