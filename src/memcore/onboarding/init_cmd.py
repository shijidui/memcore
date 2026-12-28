"""Create a vault with four independent, default-off capabilities."""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

from memcore.config import VaultPaths, atomic_write_text
from memcore.onboarding import SetupError, execute, parser, sources
from memcore.onboarding.models import install_model
from memcore.ops.ingest_policy import _epoch, _valid_endpoint
from memcore.ops.permissions import enforce_vault_permissions
from memcore.storage.index_db import sync_index_db
from memcore.storage.locks import VaultWriteLock
from memcore.storage.runtime_db import open_runtime_db

PROFILE = """# PROFILE · 个人画像

## 1 身份与称呼

## 2 当前状态

## 3 目标与约束

## 4 学习和工作方式

## 5 日常生活

## 6 沟通偏好

## 7 待确认事项

## 8 修改规则

仅在本人确认后更新画像，保留核实日期。

## 9 待核对提案
"""
WORKING = """# WORKING · 近期状态

## 近期主线与进展

## 近期在纠结的事 / 待定决策

## 近期承诺与 DDL

## 近期情绪、作息与生活片段
"""


def _ask(args):
    def yes(question):
        return input(question + " [y/N] ").strip().lower() in {"y", "yes", "是"}

    if args.model_source is None:
        args.model_source = input("向量模型 none/offline/hf/mirror [none] ").strip() or "none"
    if args.model_source == "offline" and not args.model_dir:
        args.model_dir = input("本地模型目录 ").strip()
    if args.enable_ingest or yes("允许持续采集会话？"):
        args.enable_ingest = True
        args.sources = args.sources or input("来源 agy,claude,codex,dsh,gemini（用逗号分隔） ").strip()
        args.start_after = args.start_after or input("带时区的 ISO 起点 [现在] ").strip()
    if args.enable_llm or yes("允许将合规会话发送到指定模型提炼？"):
        args.enable_llm = True
        args.llm_base_url = args.llm_base_url or input("模型端点 ").strip()
        args.llm_model = args.llm_model or input("模型名称 ").strip()
        if not args.llm_keychain_service:
            args.llm_api_key_env = input("密钥环境变量名（勿输入密钥） [MEMCORE_API_KEY] ").strip() or args.llm_api_key_env
    if args.enable_git or yes("启用已有 Git 仓库的备份？"):
        args.enable_git = True
        args.git_auto_commit = args.git_auto_commit or yes("允许自动提交？")
        if args.git_auto_commit:
            args.git_auto_push = args.git_auto_push or yes("允许自动推送？")


def _config(args):
    start = args.start_after or datetime.now().astimezone().isoformat()
    _epoch(start)
    names = sources(args.sources, required=False)
    if args.llm_base_url and not _valid_endpoint(args.llm_base_url):
        raise SetupError("Invalid LLM endpoint")
    if args.enable_llm and not (args.llm_base_url and args.llm_model.strip()):
        raise SetupError("--enable-llm requires --llm-base-url and --llm-model")
    if args.llm_api_key_env and not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", args.llm_api_key_env):
        raise SetupError("Expected a credential environment variable name")
    if (args.git_auto_push and not args.git_auto_commit) or (args.git_auto_commit and not args.enable_git):
        raise SetupError("Git push requires auto-commit, and auto-commit requires --enable-git")
    sections = {
        "ingest": dict(enabled=args.enable_ingest, sources=names if args.enable_ingest else [], start_after=start),
        "llm": dict(enabled=args.enable_llm, base_url=args.llm_base_url, model=args.llm_model,
                    api_key_env=args.llm_api_key_env, keychain_service=args.llm_keychain_service),
        "git": dict(enabled=args.enable_git, auto_commit=args.git_auto_commit, auto_push=args.git_auto_push),
    }
    lines = []
    for section, fields in sections.items():
        lines.append(f"[{section}]")
        for key, value in fields.items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
        lines.append("")
    return "\n".join(lines)


def initialize(args):
    paths = VaultPaths.from_dir(args.vault)
    root = paths.root
    if root in (Path.home().resolve(), Path(root.anchor)):
        raise SetupError("Choose a dedicated vault directory")
    entities = paths.state_dir / "entities.json"
    for path in (paths.state_dir, paths.index_dir, paths.observations_dir, paths.config_toml, paths.index_db,
                 paths.runtime_db, paths.write_lock_file, paths.profile_md, paths.working_md, paths.ssot_rev_file, entities):
        if path.resolve() != path:
            raise SetupError("Refusing linked vault entries")
    if paths.config_toml.exists() and not paths.config_toml.is_file():
        raise SetupError("Invalid configuration path")
    original = paths.config_toml.read_bytes() if paths.config_toml.is_file() else None
    existing = original is not None and not args.force
    if not existing and not (args.non_interactive or args.json) and sys.stdin.isatty():
        _ask(args)
    config = None if existing else _config(args)
    for directory in (root, paths.state_dir, paths.index_dir, paths.observations_dir, paths.index_dir / "logs"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if enforce_vault_permissions(paths)["errors"]:
        raise SetupError("Cannot secure vault")
    with VaultWriteLock(paths.write_lock_file, timeout=5):
        # Publish the grants last. Interrupted setup must not create a legacy (unbounded) vault.
        if original is None:
            if paths.config_toml.exists():
                raise SetupError("Configuration appeared during setup")
            safe = build_parser().parse_args(["--vault", str(root), "--non-interactive"])
            disabled = _config(safe)
            atomic_write_text(paths.config_toml, disabled)
            original = disabled.encode()
        model = install_model(paths, args.model_source or "none", args.model_dir, args.allow_custom_model)
        if paths.config_toml.read_bytes() != original:
            raise SetupError("Configuration changed during setup")
        for path, text in [(paths.profile_md, PROFILE), (paths.working_md, WORKING),
                           (entities, '{"entities":[]}\n'), (paths.ssot_rev_file, "0\n"),
                           (root / ".gitignore", ".index/\n*.sqlite*\n")]:
            if not path.exists() or (args.force and path in (paths.profile_md, paths.working_md)):
                atomic_write_text(path, text)
        if not paths.index_db.exists() or model["installed"]:
            sync_index_db(paths, use_daemon=False, ssot_rev=int(paths.ssot_rev_file.read_bytes()))
        if not paths.runtime_db.exists():
            open_runtime_db(paths.runtime_db).close()
        if enforce_vault_permissions(paths)["errors"]:
            raise SetupError("Cannot secure vault")
        if config is not None:
            if paths.config_toml.read_bytes() != original:
                raise SetupError("Configuration changed during setup")
            atomic_write_text(paths.config_toml, config)
    return dict(ok=True, status="preserved" if existing else "initialized", vault=str(root), model=model)


def build_parser():
    p = parser("init", "Create an empty vault. All optional capabilities default to off.")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--force", action="store_true", help="Replace profile, working document and configuration")
    p.add_argument("--model-source", choices=("none", "offline", "hf", "mirror"))
    p.add_argument("--model-dir", type=Path)
    p.add_argument("--allow-custom-model", action="store_true")
    p.add_argument("--enable-ingest", action="store_true")
    p.add_argument("--sources", default="")
    p.add_argument("--start-after", default="", help="ISO timestamp with timezone (default now)")
    p.add_argument("--enable-llm", action="store_true")
    p.add_argument("--llm-base-url", default="")
    p.add_argument("--llm-model", default="")
    p.add_argument("--llm-api-key-env", default="MEMCORE_API_KEY")
    p.add_argument("--llm-keychain-service", default="")
    p.add_argument("--enable-git", action="store_true")
    p.add_argument("--git-auto-commit", action="store_true")
    p.add_argument("--git-auto-push", action="store_true")
    return p


def main(argv=None):
    return execute(build_parser().parse_args(argv), initialize, command="init")
