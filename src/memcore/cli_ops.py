"""M4 operational CLI subcommands (`forget`, `undo`, `rebuild`, `nightly`, `profile`, `chmod`, `launchd`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths


def register_ops_subcommands(sub: Any) -> None:
    p_fg = sub.add_parser("forget", help="Soft-retract a memory entry by mem_id (reversible via undo)")
    p_fg.add_argument("mem_id", help="Target immutable mem_id")
    p_fg.add_argument("--impact-only", action="store_true", help="Preview references without changing the vault")
    p_fg.add_argument("--reason", default="", help="Retraction reason")
    p_fg.add_argument("--vault", default="")
    p_fg.add_argument("--sock", default="")
    p_fg.add_argument("--no-daemon", action="store_true")

    p_un = sub.add_parser("undo", help="Undo a previous forget transaction by tx_id")
    p_un.add_argument("tx_id", help="Transaction ID returned by `memcore forget`")
    p_un.add_argument("--vault", default="")
    p_un.add_argument("--sock", default="")
    p_un.add_argument("--no-daemon", action="store_true")

    p_rb = sub.add_parser("rebuild", help="Losslessly rebuild .index/ & adapters from pure-text SSOT")
    p_rb.add_argument("--vault", default="")
    p_rb.add_argument("--sock", default="")
    p_rb.add_argument("--no-daemon", action="store_true")

    p_cm = sub.add_parser("chmod", help="Enforce least-privilege 0700/0600 Vault permissions")
    p_cm.add_argument("--vault", default="")

    for name in ("launchd", "scheduler"):
        preview = sub.add_parser(name, help="Preview local scheduling templates without installing them")
        if name == "scheduler":
            preview.add_argument("--platform", choices=["auto", "macos", "linux", "windows"], default="auto")
        preview.add_argument("--vault", default="")
        preview.add_argument("--python-bin", default="")
        preview.add_argument("--model-dir", default="")
        preview.add_argument("--interval", type=int, default=3600)
        preview.add_argument("--target", choices=["all", "nightly", "daemon"], default="all")
        preview.add_argument("--print", action="store_true", help="Print only (default)")
        mode = preview.add_mutually_exclusive_group()
        mode.add_argument("--installed", action="store_true", default=None)
        mode.add_argument("--source", dest="installed", action="store_false", default=None)

    sub.add_parser("nightly", help="Run V4 nightly / hourly-check ingestion pipeline (forwarded by cli.py)")
    sub.add_parser("profile", help="Manage PROFILE.md §9 proposals & section verification dates (forwarded by cli.py)")


def dispatch_ops_command(args: argparse.Namespace) -> int | None:
    cmd = args.command
    if cmd == "forget":
        from memcore.ops.forget_undo import forget_memory, inspect_forget_impact

        paths = VaultPaths.from_dir(args.vault or None)
        if args.impact_only:
            print(json.dumps(inspect_forget_impact(paths, args.mem_id), ensure_ascii=False, indent=2))
            return 0
        res = forget_memory(
            paths,
            args.mem_id,
            reason=args.reason,
            use_daemon=not args.no_daemon,
            sock_path=Path(args.sock) if args.sock else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if cmd == "undo":
        from memcore.ops.forget_undo import undo_transaction

        paths = VaultPaths.from_dir(args.vault or None)
        res = undo_transaction(
            paths,
            args.tx_id,
            use_daemon=not args.no_daemon,
            sock_path=Path(args.sock) if args.sock else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if cmd == "rebuild":
        from memcore.ops.rebuild import rebuild_vault

        paths = VaultPaths.from_dir(args.vault or None)
        res = rebuild_vault(
            paths,
            use_daemon=not args.no_daemon,
            sock_path=Path(args.sock) if args.sock else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if cmd == "chmod":
        from memcore.ops.permissions import enforce_vault_permissions

        paths = VaultPaths.from_dir(args.vault or None)
        res = enforce_vault_permissions(paths)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return int(bool(res["errors"]))

    if cmd in ("launchd", "scheduler"):
        from memcore.platform.scheduler import render_scheduler

        paths = VaultPaths.from_dir(args.vault or None)
        output = render_scheduler(
            platform=getattr(args, "platform", "macos"), installed=args.installed,
            vault_dir=paths.root,
            python_bin=args.python_bin or None,
            model_dir=args.model_dir or None,
            interval_sec=args.interval,
            target=args.target,
        )
        print(output, end="")
        return 0

    return None
