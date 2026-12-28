"""Lightweight CLI subcommands for `memcore remember` and `memcore search`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from memcore.config import VaultPaths
from memcore.mcp.errors import error_code
from memcore.onboarding.format_cli import format_result
from memcore.ops.remember import VALID_MEMORY_TYPES, VALID_SECTIONS, remember_memory


def remember_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="memcore remember",
        description="Save a manual memory directly to Markdown and index it immediately (zero LLM required).",
        allow_abbrev=False,
    )
    p.add_argument("fact", help="Objective fact, preference, or project decision to remember")
    p.add_argument("--title", default="", help="Optional short title")
    p.add_argument("--type", dest="memory_type", choices=VALID_MEMORY_TYPES, default="fact")
    p.add_argument("--entity", default="", help="Optional comma-separated entity/project tags")
    p.add_argument("--section", choices=VALID_SECTIONS, default="样本")
    p.add_argument("--idempotency-key", default="", help="Optional client idempotency key")
    p.add_argument("--vault", type=Path, default=None, help="Vault directory (default: ~/MemCore when installed)")
    p.add_argument("--sock", default="")
    p.add_argument("--no-daemon", action="store_true")
    p.add_argument("--sync-git", action="store_true")
    p.add_argument("--lang", choices=("auto", "en", "zh"), default="auto")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    paths = VaultPaths.from_dir(args.vault)
    entities = [e.strip() for e in args.entity.split(",") if e.strip()]
    try:
        res = remember_memory(
            paths,
            args.fact,
            title=args.title,
            memory_type=args.memory_type,
            entity_ids=entities,
            section=args.section,
            idempotency_key=args.idempotency_key,
            sync_git=args.sync_git,
            use_daemon=not args.no_daemon,
            sock_path=Path(args.sock) if args.sock else None,
        )
        out = {k: v for k, v in res.items() if k != "commit"}
    except Exception as exc:
        out = {"ok": False, "code": error_code(exc), "reason": str(exc) if isinstance(exc, ValueError) else error_code(exc)}

    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(format_result("remember", out, lang=args.lang))
    return 0 if out.get("ok") else 1


def search_main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="memcore search",
        description="Search your local memory vault (defaults to explicit retrieval mode).",
        allow_abbrev=False,
    )
    p.add_argument("query", help="Search query")
    p.add_argument("--mode", choices=("explicit", "hook"), default="explicit")
    p.add_argument("--cwd", default="", help="Optional workspace path for project scoping")
    p.add_argument("--top-k", type=int, default=None, help="Max results (default: 10 explicit, 3 hook)")
    p.add_argument("--vault", type=Path, default=None, help="Vault directory (default: ~/MemCore when installed)")
    p.add_argument("--no-daemon", action="store_true")
    p.add_argument("--explain", action="store_true", help="Include retrieval trace in JSON output")
    p.add_argument("--lang", choices=("auto", "en", "zh"), default="auto")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    from memcore.ui.views_ui import search_with_diagnostics

    paths = VaultPaths.from_dir(args.vault)
    eff_k = args.top_k if args.top_k is not None else (10 if args.mode == "explicit" else 3)
    res = search_with_diagnostics(
        paths,
        args.query,
        cwd=args.cwd,
        top_k=eff_k,
        mode=args.mode,
        use_daemon=not args.no_daemon,
    )
    if args.json:
        payload = dict(res)
        if not args.explain:
            payload.pop("trace", None)
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(format_result("search", res, lang=args.lang))
    return 0
