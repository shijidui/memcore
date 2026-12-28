"""Guided one-stop setup (`memcore setup`) enforcing fail-closed M5c authorization order."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.onboarding import SetupError, execute, parser
from memcore.onboarding.init_cmd import build_parser as init_parser, initialize
from memcore.onboarding.onboard_cmd import onboard
from memcore.ops.remember import remember_memory


def run_setup(args: argparse.Namespace) -> dict[str, Any]:
    paths = VaultPaths.from_dir(args.vault)
    steps_completed: list[str] = []
    clients_arg = (args.clients or "").strip()
    wants_onboard = bool(clients_arg or args.verify_recall or args.print_mcp or args.scheduler != "none")
    vault_q = f'"{paths.root}"'
    next_steps = [
        f"memcore ui --vault {vault_q} --no-daemon",
        f'memcore remember "Prefer concise answers" --vault {vault_q}',
        f'memcore search "concise" --vault {vault_q}',
    ]

    if args.dry_run:
        planned = ["init"]
        if (args.first_memory or "").strip():
            planned.append("first_memory")
        if wants_onboard:
            planned.append("onboard")
        preview: dict[str, Any] = {
            "ok": True,
            "status": "dry_run",
            "vault": str(paths.root),
            "planned_steps": planned,
            "steps_completed": [],
            "next_steps": next_steps,
        }
        if wants_onboard and (paths.config_toml.is_file() or paths.profile_md.is_file()):
            ob_ns = argparse.Namespace(
                vault=paths.root, clients=clients_arg, home_dir=args.home_dir, installed=args.installed,
                python=args.python, print_mcp=args.print_mcp, dry_run=True, scheduler=args.scheduler,
                scheduler_target=args.scheduler_target, scheduler_dir=args.scheduler_dir,
                platform=args.platform, verify=args.verify, verify_recall=args.verify_recall,
            )
            preview["onboard"] = onboard(ob_ns)
        return preview

    result: dict[str, Any] = {
        "ok": True,
        "status": "ready",
        "vault": str(paths.root),
        "steps_completed": steps_completed,
    }

    try:
        # Step 1: Fail-closed vault initialization (all optional grants off unless explicitly enabled).
        init_argv = ["--vault", str(paths.root)]
        if args.non_interactive or args.json:
            init_argv.append("--non-interactive")
        if args.model_source:
            init_argv.extend(["--model-source", args.model_source])
        if args.model_dir:
            init_argv.extend(["--model-dir", str(args.model_dir)])
        if args.allow_custom_model:
            init_argv.append("--allow-custom-model")
        if args.enable_ingest:
            init_argv.append("--enable-ingest")
        if args.sources:
            init_argv.extend(["--sources", args.sources])
        if args.start_after:
            init_argv.extend(["--start-after", args.start_after])
        if args.enable_llm:
            init_argv.append("--enable-llm")
        if args.llm_base_url:
            init_argv.extend(["--llm-base-url", args.llm_base_url])
        if args.llm_model:
            init_argv.extend(["--llm-model", args.llm_model])
        if args.llm_api_key_env:
            init_argv.extend(["--llm-api-key-env", args.llm_api_key_env])
        if args.llm_keychain_service:
            init_argv.extend(["--llm-keychain-service", args.llm_keychain_service])
        if args.enable_git:
            init_argv.append("--enable-git")
        if args.git_auto_commit:
            init_argv.append("--git-auto-commit")
        if args.git_auto_push:
            init_argv.append("--git-auto-push")

        init_args = init_parser().parse_args(init_argv)
        init_res = initialize(init_args)
        result["init"] = init_res
        steps_completed.append("init")

        # Step 2 (optional): Record an initial zero-LLM memory right away.
        if (args.first_memory or "").strip():
            mem_res = remember_memory(
                paths,
                args.first_memory.strip(),
                title=args.first_title.strip(),
                memory_type=args.first_type,
                sync_git=False,
                use_daemon=False,
            )
            result["first_memory"] = {
                "mem_id": mem_res["mem_id"],
                "doc_date": mem_res["doc_date"],
                "doc_path": mem_res["doc_path"],
            }
            steps_completed.append("first_memory")

        # Step 3 (optional): Connect selected AI coding clients / scheduler / verify sandbox recall.
        if wants_onboard:
            ob_ns = argparse.Namespace(
                vault=paths.root,
                clients=clients_arg,
                home_dir=args.home_dir,
                installed=args.installed,
                python=args.python,
                print_mcp=args.print_mcp,
                dry_run=False,
                scheduler=args.scheduler,
                scheduler_target=args.scheduler_target,
                scheduler_dir=args.scheduler_dir,
                platform=args.platform,
                verify=args.verify,
                verify_recall=args.verify_recall,
            )
            result["onboard"] = onboard(ob_ns)
            steps_completed.append("onboard")
    except Exception as exc:
        return {
            "ok": False,
            "status": "partial_error" if steps_completed else "error",
            "vault": str(paths.root),
            "steps_completed": steps_completed,
            "reason": str(exc) if isinstance(exc, SetupError) else type(exc).__name__,
        }

    result["next_steps"] = next_steps
    return result


def build_parser() -> argparse.ArgumentParser:
    p = parser("setup", "Guided local-first vault setup. Safe defaults: all optional grants off.")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--model-source", choices=("none", "offline", "hf", "mirror"))
    p.add_argument("--model-dir", type=Path)
    p.add_argument("--allow-custom-model", action="store_true")
    p.add_argument("--enable-ingest", action="store_true")
    p.add_argument("--sources", default="")
    p.add_argument("--start-after", default="")
    p.add_argument("--enable-llm", action="store_true")
    p.add_argument("--llm-base-url", default="")
    p.add_argument("--llm-model", default="")
    p.add_argument("--llm-api-key-env", default="MEMCORE_API_KEY")
    p.add_argument("--llm-keychain-service", default="")
    p.add_argument("--enable-git", action="store_true")
    p.add_argument("--git-auto-commit", action="store_true")
    p.add_argument("--git-auto-push", action="store_true")
    p.add_argument("--first-memory", default="", help="Optional first memory to store immediately (zero LLM)")
    p.add_argument("--first-title", default="")
    p.add_argument("--first-type", default="fact")
    p.add_argument("--clients", default="", help="Optional comma-separated clients to onboard (antigravity,claude,codex)")
    p.add_argument("--home-dir", type=Path)
    p.add_argument("--installed", action="store_true", default=None)
    p.add_argument("--python", type=Path)
    p.add_argument("--print-mcp", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--scheduler", choices=("none", "print", "install"), default="none")
    p.add_argument("--scheduler-target", choices=("all", "daemon", "nightly"))
    p.add_argument("--scheduler-dir", type=Path)
    p.add_argument("--platform", choices=("auto", "macos", "linux", "windows"), default="auto")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--verify-recall", action="store_true")
    return p


def main(argv=None) -> int:
    return execute(build_parser().parse_args(argv), run_setup, command="setup")
