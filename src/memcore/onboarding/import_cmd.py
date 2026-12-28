"""One-time, explicitly bounded history import. The persistent grants are never edited."""
from __future__ import annotations

import time
from dataclasses import asdict
from datetime import datetime, timezone

from memcore.config import VaultPaths
from memcore.onboarding import SetupError, execute, parser, sources
from memcore.ops.ingest_policy import _epoch, resolve_policies
from memcore.ops.nightly import run_nightly
from memcore.ops.tx_git import resolve_git_sync_policy


def run_import(args, *, provider=None, source_overrides=None):
    paths = VaultPaths.from_dir(args.vault)
    names = sources(args.sources)
    if not paths.config_toml.is_file() and not paths.profile_md.is_file():
        raise SetupError("Initialize the vault first")
    if min(args.daily_token_limit, args.max_chars, args.max_batches) <= 0:
        raise SetupError("Budget and batch limits must be positive")
    days = args.since_days
    if days is None:
        days = 0 if args.after else 30
    if days < 0:
        raise SetupError("--since-days cannot be negative")
    boundary = _epoch(args.after) if args.after else 0.0
    if days:
        boundary = max(boundary, time.time() - days * 86400)
    ingest, llm = resolve_policies(paths)
    if not ingest.valid:
        raise SetupError("Invalid authorization configuration")
    options = None if llm.legacy_fallback else llm.provider_options(args.base_url, args.model)
    endpoint = options["base_url"] if options else "unconfigured"
    summary = dict(sources=names, since_days=days, after=datetime.fromtimestamp(boundary, timezone.utc).isoformat(),
                   llm_endpoint=endpoint, model=options["model"] if options else "",
                   daily_token_limit=args.daily_token_limit, max_chars=args.max_chars, max_batches=args.max_batches,
                   git_policy=asdict(resolve_git_sync_policy(paths)))
    if args.apply and not options:
        return dict(summary, ok=False, status="llm_not_configured", cursors_advanced=0,
                    reason="Authorize a model and endpoint before applying")
    result = run_nightly(
        paths.root, sources=",".join(names), since_days=days, gemini_path=args.gemini_path,
        dry_run=not args.apply, backfill=True, ignore_ingest_disabled=True, start_after_override=boundary,
        max_chars=args.max_chars, max_batches=args.max_batches, daily_token_limit=args.daily_token_limit,
        base_url=args.base_url, model=args.model, use_daemon=not args.no_daemon,
        provider=provider, source_overrides=source_overrides,
    )
    # Omit model output, source paths, rejection details and transport diagnostics.
    fields = ("ok", "status", "scanned_sessions", "substantive_sessions", "packed_batches", "deferred_sessions",
              "estimated_chars", "estimated_tokens", "cursors_advanced", "batches_run", "skipped", "pending_git_tx")
    summary.update({key: result[key] for key in fields if key in result})
    if not args.apply:
        summary["cursors_advanced"] = 0
    return summary


def build_parser():
    p = parser("import", "Preview a one-time import. Only --apply may write or contact the model.")
    p.add_argument("--sources", required=True, help="Comma-separated agy,claude,codex,dsh,gemini")
    p.add_argument("--since-days", type=int, help="Default 30 days without --after. Zero for all dated records")
    p.add_argument("--after", help="Inclusive ISO timestamp with timezone")
    p.add_argument("--gemini-path", default="")
    p.add_argument("--max-batches", type=int, default=3)
    p.add_argument("--max-chars", type=int, default=24000)
    p.add_argument("--daily-token-limit", type=int, default=200000)
    p.add_argument("--base-url", default="")
    p.add_argument("--model", default="")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--no-daemon", action="store_true")
    return p


def main(argv=None):
    return execute(build_parser().parse_args(argv), run_import, command="import")
