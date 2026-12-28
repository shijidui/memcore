"""Unified `memcore` CLI entrypoint (lightweight stdlib dispatch)."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    pass
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "hook":
        from memcore.hooks.cli import main as hook_main

        return hook_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "mcp":
        from memcore.mcp.server import main as mcp_main

        return mcp_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "export-oss":
        from memcore.onboarding.exporter import main as export_main

        return export_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "ui":
        from memcore.ui.server import main as ui_main

        return ui_main(raw_argv[1:])
    if raw_argv and raw_argv[0] in ("init", "onboard", "import", "setup"):
        from importlib import import_module
        return import_module(f"memcore.onboarding.{raw_argv[0]}_cmd").main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "remember":
        from memcore.ops.cli_memory import remember_main

        return remember_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "search":
        from memcore.ops.cli_memory import search_main

        return search_main(raw_argv[1:])
    if raw_argv and raw_argv[0] in ("nightly", "profile"):
        if raw_argv[0] == "nightly":
            from memcore.ops.nightly import main as nightly_main

            return nightly_main(raw_argv[1:])
        from memcore.state.profile_ctl import main as profile_main

        return profile_main(raw_argv[1:])

    import argparse
    from memcore.cli_ops import dispatch_ops_command, register_ops_subcommands
    from memcore.config import VaultPaths
    from memcore.storage.crash_protocol import reconcile_crash_state
    from memcore.storage.index_db import migrate_legacy_single_db, sync_index_db

    parser = argparse.ArgumentParser(prog="memcore", description="MemCore V4 personal memory kernel CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Guided local-first setup (init vault + optional memory & client onboarding)")
    sub.add_parser("init", help="Initialize a private vault with optional capabilities off by default")
    sub.add_parser("remember", help="Save a manual memory directly to Markdown and index it immediately")
    sub.add_parser("search", help="Search your local memory vault (explicit mode by default)")
    sub.add_parser("onboard", help="Connect client hooks and prepare scheduler templates")
    sub.add_parser("import", help="Preview or apply a one-time history import")

    sub.add_parser("export-oss", help="Export and scan a fixed Git snapshot for manual review")

    p_doc = sub.add_parser("doctor", help="Run dual-DB and client hook diagnostics")
    p_doc.add_argument("--vault", default="")
    p_doc.add_argument("--codex-dir", default="")
    p_doc.add_argument("--no-daemon", action="store_true", help="Check a core-only installation")
    p_doc.add_argument("--full", action="store_true")

    # Hook arguments are parsed by hooks.cli before loading operational commands.
    sub.add_parser("hook", help="Run unified zero-heavy-dep hook handler")
    sub.add_parser("mcp", help="Serve memory tools and read-only resources over stdio")
    sub.add_parser("ui", help="Open the local memory review dashboard")

    p_daemon = sub.add_parser("daemon", help="Start local ONNX embedding & matrix search daemon")
    p_daemon.add_argument("--vault", default="")
    p_daemon.add_argument("--model-dir", default="")
    p_daemon.add_argument("--sock", default="")
    p_daemon.add_argument("--transport", choices=["unix", "tcp"])
    p_daemon.add_argument("--reranker-dir", default="")
    p_daemon.add_argument("--reranker-provider", default="")
    p_daemon.add_argument("--reranker-max-length", type=int, default=None)
    p_daemon.add_argument("--reranker-intra-threads", type=int, default=None)

    p_exp = sub.add_parser("explain", help="Explain Layer 0..5 retrieval decision for a query")
    p_exp.add_argument("--mode", choices=("hook", "explicit"), default="hook")
    p_exp.add_argument("query", help="Query string to explain")
    p_exp.add_argument("--cwd", default="", help="Simulated workspace directory")
    p_exp.add_argument("--vault", default="")
    p_exp.add_argument("--sock", default="")
    p_exp.add_argument("--no-daemon", action="store_true")
    p_exp.add_argument("--no-reranker", action="store_true")
    p_exp.add_argument("--json", action="store_true")

    p_bench = sub.add_parser("bench", help="Run 4-quadrant retrieval benchmark against sandbox daemon")
    p_bench.add_argument("--bench-file", required=True)
    p_bench.add_argument("--demo-vault", required=True)
    p_bench.add_argument("--model-dir", required=True)
    p_bench.add_argument("--reranker-dir", default="")
    p_bench.add_argument("--reranker-provider", default="CPUExecutionProvider")
    p_bench.add_argument("--reranker-max-length", type=int, default=256)
    p_bench.add_argument("--reranker-intra-threads", type=int, default=4)
    p_bench.add_argument("--top-rerank", type=int, default=6)
    p_bench.add_argument("--rrf-k", type=int, default=60)
    p_bench.add_argument("--min-rerank-triggers", type=int, default=100)
    p_bench.add_argument("--max-attempts", type=int, default=200)
    p_bench.add_argument("--warmup", type=int, default=4)
    p_bench.add_argument("--wall-samples", type=int, default=24)

    p_mig = sub.add_parser("migrate-db", help="Split legacy memory.sqlite once, preserve existing dual DBs and check sources with doctor")
    p_mig.add_argument("--vault", default="")

    p_rec = sub.add_parser("reconcile", help="Reconcile ssot.rev vs index.sqlite crash state")
    p_rec.add_argument("--vault", default="")
    p_rec.add_argument("--no-daemon", action="store_true")

    p_sync = sub.add_parser("sync", help="Sync observations/*.md into index.sqlite and update index.rev")
    p_sync.add_argument("--vault", default="")
    p_sync.add_argument("--no-daemon", action="store_true")

    p_m2 = sub.add_parser("migrate", help="Deterministically assign mem_id/type/ent and bootstrap working.json")
    p_m2.add_argument("--vault", default="")
    p_m2.add_argument("--dry-run", action="store_true", help="Report migration stats without modifying files (default)")
    p_m2.add_argument("--apply", action="store_true", help="Atomically apply migration to vault files")
    p_m2.add_argument("--no-daemon", action="store_true")
    p_m2.add_argument("--retag-entities", action="store_true", help="Preview entity-only changes")
    p_m2.add_argument("--include-expansions", action="store_true")
    p_m2.add_argument("--plan-digest")

    register_ops_subcommands(sub)

    args = parser.parse_args(argv)
    ops_rc = dispatch_ops_command(args)
    if ops_rc is not None:
        return ops_rc

    if args.command == "doctor":
        from memcore.doctor import main as doctor_main

        d_argv: list[str] = []
        if args.vault:
            d_argv.extend(["--vault", args.vault])
        if args.codex_dir:
            d_argv.extend(["--codex-dir", args.codex_dir])
        if args.no_daemon:
            d_argv.append("--no-daemon")
        if args.full:
            d_argv.append("--full")
        return doctor_main(d_argv)

    if args.command == "daemon":
        from memcore.retrieval.daemon import main as daemon_main

        dm_argv: list[str] = []
        if args.vault:
            dm_argv.extend(["--vault", args.vault])
        if args.model_dir:
            dm_argv.extend(["--model-dir", args.model_dir])
        if args.sock:
            dm_argv.extend(["--sock", args.sock])
        if args.transport:
            dm_argv.extend(["--transport", args.transport])
        if args.reranker_dir:
            dm_argv.extend(["--reranker-dir", args.reranker_dir])
        if args.reranker_provider:
            dm_argv.extend(["--reranker-provider", args.reranker_provider])
        if args.reranker_max_length is not None:
            dm_argv.extend(["--reranker-max-length", str(args.reranker_max_length)])
        if args.reranker_intra_threads is not None:
            dm_argv.extend(["--reranker-intra-threads", str(args.reranker_intra_threads)])
        return daemon_main(dm_argv)

    if args.command == "explain":
        from memcore.retrieval.explain import run_explain

        out = run_explain(
            mode=args.mode,
            query=args.query,
            cwd=args.cwd,
            vault_dir=args.vault or None,
            sock_path=Path(args.sock) if args.sock else None,
            use_daemon=not args.no_daemon,
            use_reranker=not args.no_reranker,
            as_json=args.json,
        )
        print(out)
        return 0

    if args.command == "bench":
        from memcore.retrieval.bench_runner import run_retrieval_benchmark

        try:
            res = run_retrieval_benchmark(
                bench_file=Path(args.bench_file),
                demo_vault=Path(args.demo_vault),
                model_dir=Path(args.model_dir),
                reranker_dir=Path(args.reranker_dir) if args.reranker_dir else None,
                reranker_provider=args.reranker_provider,
                reranker_max_length=args.reranker_max_length,
                reranker_intra_threads=args.reranker_intra_threads,
                top_rerank=args.top_rerank,
                rrf_k=args.rrf_k, min_rerank_triggers=args.min_rerank_triggers,
                max_attempts=args.max_attempts, warmup=args.warmup, wall_samples=args.wall_samples,
            )
        except (ValueError, OSError, RuntimeError) as exc:
            print(json.dumps({"gate": "FAIL", "detail": str(exc)}, ensure_ascii=False))
            return 1
        from memcore.retrieval.bench_gate import evaluate_bench_result
        status, detail = evaluate_bench_result(res, expect_reranker=bool(args.reranker_dir))
        print(json.dumps(dict(res, gate=status, detail=detail), ensure_ascii=False, indent=2))
        return 0 if status == "PASS" else 1

    if args.command == "migrate-db":
        from memcore.storage.locks import VaultWriteLock

        paths = VaultPaths.from_dir(args.vault or None)
        import sqlite3
        from memcore.storage.migration_guard import UnsafeSplit

        try:
            if paths.index_dir.resolve() != paths.index_dir:
                raise UnsafeSplit("linked index directory")
            with VaultWriteLock(paths.write_lock_file, timeout=5.0):
                res = migrate_legacy_single_db(paths.root)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, OverflowError) as exc:
            reason = str(exc) if isinstance(exc, UnsafeSplit) else type(exc).__name__
            print(json.dumps(dict(error=reason, action="blocked",
                                  next="Stop writers, back up all files and verify or recover the pair "
                                       "and revisions before retrying. Do not force sync.")))
            return 1
        res["next"] = ('Sources unchecked. Set V to this vault and run memcore doctor --vault "$V" --no-daemon. '
                       'Keep legacy backup. Verify Markdown before sync, which can delete cache-only rows.')
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.command == "reconcile":
        paths = VaultPaths.from_dir(args.vault or None)
        res = reconcile_crash_state(paths, use_daemon=not args.no_daemon)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.command == "sync":
        from memcore.storage.locks import VaultWriteLock

        paths = VaultPaths.from_dir(args.vault or None)
        with VaultWriteLock(paths.write_lock_file, timeout=5.0):
            res = sync_index_db(paths, use_daemon=not args.no_daemon)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.command == "migrate":
        from memcore.state.migrate import migrate_vault

        paths = VaultPaths.from_dir(args.vault or None)
        do_apply = bool(args.apply) and not bool(args.dry_run)
        if args.retag_entities:
            from memcore.state.retag import retag_entities
            try:
                res = retag_entities(paths, apply=do_apply, include_expansions=args.include_expansions,
                                     plan_digest=args.plan_digest, use_daemon=not args.no_daemon)
            except (ValueError, RuntimeError, OSError) as exc:
                print(json.dumps(dict(ok=False, error=str(exc)), ensure_ascii=False))
                return 1
        else:
            if args.include_expansions or args.plan_digest is not None:
                parser.error("Retag options require --retag-entities")
            res = migrate_vault(paths, apply=do_apply, use_daemon=not args.no_daemon)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
