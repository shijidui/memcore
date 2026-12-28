"""Connect selected clients and render scheduler files without starting services."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.doctor_codex import check_codex_hooks_trust
from memcore.doctor_runtime import inspect_runtime_surface
from memcore.onboarding import SetupError, execute, parser
from memcore.onboarding.clients import CLIENTS, install_clients, render_mcp_snippet
from memcore.ops.ingest_policy import resolve_ingest_policy
from memcore.platform.scheduler import scheduler_templates


def verify_recall():
    from memcore.hooks.cli import handle_hook_event
    from memcore.onboarding.init_cmd import build_parser, initialize
    from memcore.storage.index_db import sync_index_db

    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="memcore-verify-") as tmp:
        initialize(build_parser().parse_args(["--vault", tmp, "--non-interactive"]))
        v = VaultPaths.from_dir(tmp)
        day = date.today().isoformat()
        marker = uuid.uuid4().hex[:12]
        mid = f"{day.replace('-', '')}-{marker}"
        fact = f"量子散热网格采用液冷均热板，验收编号为{marker}。"
        (v.observations_dir / f"{day}.md").write_text(
            f"## 今日样本\n1. **量子散热网格。** {fact} <!-- mem:id={mid} type=hard_constraint -->\n",
            encoding="utf-8")
        sync_index_db(v, use_daemon=False, ssot_rev=0)
        options = dict(vault_dir=v.root, use_daemon=False, env={})
        session = handle_hook_event("antigravity", "SessionStart", "{}", **options)
        if "## 1 身份与称呼" not in json.dumps(session, ensure_ascii=False):
            raise SetupError("Sandbox SessionStart failed")
        clients = {}
        for client in CLIENTS:
            agy = client == "antigravity"
            event = "PreInvocation" if agy else "UserPromptSubmit"
            question = "我之前定的量子散热网格液冷均热板验收编号是什么？"
            payload = (dict(invocationNum=0, conversationId=marker, lastUserInput=question) if agy
                       else dict(session_id=marker, prompt=question))
            response = handle_hook_event(client, event, json.dumps(payload), **options)
            with closing(connect_sqlite_ro(v.runtime_db)) as db:
                hit = db.execute("SELECT client, hit_ids FROM recall_logs ORDER BY id DESC LIMIT 1").fetchone()
            if fact not in json.dumps(response, ensure_ascii=False) or hit != (client, mid):
                raise SetupError(f"Sandbox recall failed for {client}")
            clients[client] = mid
    return dict(ok=True, mem_id=mid, clients=clients, session_start=True,
                elapsed_seconds=round(time.monotonic() - start, 3))


def onboard(args):
    paths = VaultPaths.from_dir(args.vault)
    if not paths.config_toml.is_file() and not paths.profile_md.is_file():
        raise SetupError("Initialize the vault first")
    home = (args.home_dir or Path.home()).expanduser().resolve()
    clients = list(dict.fromkeys(name.strip() for name in args.clients.split(",") if name.strip()))
    policy = resolve_ingest_policy(paths)
    target = args.scheduler_target or ("all" if policy.enabled and policy.sources != () else "daemon")
    platform = args.platform
    if platform == "auto":
        platform = {"darwin": "macos", "win32": "windows"}.get(sys.platform, sys.platform)
    options = dict(python_bin=args.python, installed=args.installed)
    files, templates = {}, {}
    if args.scheduler != "none":
        files = scheduler_templates(paths.root, platform=platform, target=target, **options)
        if args.scheduler == "install":
            default = {"macos": "Library/LaunchAgents", "linux": ".config/systemd/user",
                       "windows": "AppData/Local/MemCore/tasks"}[platform]
            directory = args.scheduler_dir.expanduser().resolve() if args.scheduler_dir else home / default
            templates = {directory / name: body.encode() for name, body in files.items()}
    result = dict(ok=True, status="dry_run" if args.dry_run else "onboarded", scheduler_target=target,
                  scheduler_files=[str(p) for p in templates])
    if args.scheduler == "print" or args.dry_run:
        result["templates"] = files
    if args.print_mcp:
        result["mcp"] = render_mcp_snippet(paths.root, **options)
    if args.verify_recall:
        result["recall"] = verify_recall()

    def verify():
        result["runtime"] = inspect_runtime_surface(paths, home_dir=home)
        result["codex_trust"] = check_codex_hooks_trust(codex_dir=home / ".codex")

    result.update(install_clients(paths.root, clients, home_dir=home, templates=templates,
                                  dry_run=args.dry_run, verify=verify if args.verify else None, **options))
    return result


def main(argv=None):
    p = parser("onboard", "Merge hooks and prepare scheduler templates. No services are started.")
    p.add_argument("--clients", default=",".join(CLIENTS), help="Comma-separated clients. Empty for scheduler only")
    p.add_argument("--home-dir", type=Path)
    p.add_argument("--installed", action="store_true", default=None)
    p.add_argument("--python", type=Path)
    p.add_argument("--print-mcp", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--scheduler", choices=("none", "print", "install"), default="print")
    p.add_argument("--scheduler-target", choices=("all", "daemon", "nightly"))
    p.add_argument("--scheduler-dir", type=Path)
    p.add_argument("--platform", choices=("auto", "macos", "linux", "windows"), default="auto")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--verify-recall", action="store_true")
    return execute(p.parse_args(argv), onboard, command="onboard")
