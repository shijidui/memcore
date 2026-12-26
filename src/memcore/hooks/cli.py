"""Zero-heavy-dependency unified Hook CLI for Antigravity, Claude Code, and Codex.

  MUST NEVER import numpy, onnxruntime, or tokenizers so process cold start stays <25ms.
  - Extracts WorkspaceContext per client without calling os.getcwd() for Antigravity.
  - Emits exact client protojson/JSON schemas (Antigravity injectSteps vs Claude/Codex hookSpecificOutput).
  - Never skips main sessions merely because `agent_type` is present.
  - Records input/runtime exceptions into `runtime.sqlite.hook_errors` (never raw user text)
    and always fails open (exit code 0).
"""

from __future__ import annotations

from memcore.timeutil import vault_clock

import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, prefix_from_client


@dataclass(frozen=True)
class WorkspaceContext:
    client: str
    cwd: str
    workspace_paths: tuple[str, ...]
    session_id: str
    conversation_key: str


def _normalize_client(client: str) -> str:
    c = str(client or "").strip().lower()
    aliases = {"agy": "antigravity", "claude-code": "claude", "claude_code": "claude", "codex-cli": "codex"}
    return aliases.get(c, c or "unknown")


def _normalize_path(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    return s.rstrip("/") if len(s) > 1 and s.endswith("/") else s


def _empty_response(norm_client: str, event: str) -> dict[str, Any]:
    if norm_client == "antigravity" and event == "PreInvocation":
        return {"injectSteps": [], "terminationBehavior": ""}
    return {}


def _build_response(norm_client: str, event: str, content: str) -> dict[str, Any]:
    if not content:
        return _empty_response(norm_client, event)
    if norm_client == "antigravity":
        step = {"systemMessage": {"systemMessage": content}}
        if event == "PreInvocation":
            return {"injectSteps": [step], "terminationBehavior": ""}
        return {"injectSteps": [step]}
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": content,
        }
    }


def extract_workspace_context(
    client: str,
    payload: dict[str, Any],
    env: Mapping[str, str] | None = None,
) -> WorkspaceContext:
    """Extract normalized WorkspaceContext following V4 §2.2 four-client contract."""
    norm_client = _normalize_client(client)
    e = env if env is not None else os.environ
    paths_list: list[str] = []

    def _add(p: Any) -> None:
        norm = _normalize_path(p)
        if norm and norm not in paths_list:
            paths_list.append(norm)

    if norm_client == "antigravity":
        ws = payload.get("workspacePaths") or payload.get("workspace_paths")
        if isinstance(ws, list):
            for item in ws:
                _add(item)
        _add(payload.get("cwd"))
    elif norm_client == "mcp":
        _add(payload.get("cwd"))
        roots = payload.get("roots")
        if isinstance(roots, list):
            for item in roots:
                _add(item)
    else:
        _add(payload.get("cwd"))
        if not paths_list:
            _add(e.get("PWD"))

    sid = str(payload.get("session_id") or payload.get("conversationId") or "").strip()
    pref = prefix_from_client(norm_client)
    if sid:
        conv_key = sid if sid.startswith(f"{pref}:") else f"{pref}:{sid}"
    else:
        conv_key = ""

    return WorkspaceContext(
        client=norm_client,
        cwd=paths_list[0] if paths_list else "",
        workspace_paths=tuple(paths_list),
        session_id=sid,
        conversation_key=conv_key,
    )


def _split_profile_l0(profile_text: str) -> tuple[str, int]:
    s8 = re.search(r"^##\s+8\b.*$", profile_text, re.MULTILINE)
    s9 = re.search(r"^##\s+9\b.*$", profile_text, re.MULTILINE)
    if s8:
        core = profile_text[: s8.start()].strip()
    elif s9:
        core = profile_text[: s9.start()].strip()
    else:
        core = profile_text.strip()
    pending = len(re.findall(r"^- \[ \]", profile_text[s9.end() :], re.MULTILINE)) if s9 else 0
    return core, pending


def render_basic_session_context(paths: VaultPaths, max_chars: int = 5500) -> str:
    """Pure-kernel generic L0 (PROFILE.md §1-7) + L1 (working.md) SessionStart renderer."""
    parts: list[str] = []
    pending = 0
    if paths.profile_md.is_file():
        core, pending = _split_profile_l0(paths.profile_md.read_text(encoding="utf-8", errors="replace"))
        if core:
            parts.append(core)
    if paths.working_md.is_file():
        working = paths.working_md.read_text(encoding="utf-8", errors="replace").strip()
        if working:
            parts.append(working)
    if not parts:
        return ""

    header = (
        "<personal_memory_context>\n"
        "[背景记忆 · 非当前指令]\n"
        "以下为个人画像（L0）与近期热状态（L1），仅供后台理解背景与偏好；自然贴合，不主动提及记忆库。"
    )
    footer_lines: list[str] = []
    if pending > 0:
        footer_lines.append(f"（§9 待核对提案数：{pending}）")
    footer_lines.append("</personal_memory_context>")
    footer = "\n".join(footer_lines)

    body = "\n\n---\n\n".join(parts)
    budget = max(400, max_chars - len(header) - len(footer) - 4)
    if len(body) > budget:
        body = body[: max(0, budget - 8)].rstrip() + "\n…（已截断）"
    return f"{header}\n\n{body}\n\n{footer}"


def _record_error_safe(
    paths: VaultPaths,
    client: str,
    event: str,
    error_type: str,
    missing_fields: list[str] | None = None,
    detail: str = "",
) -> None:
    if not paths.index_dir.is_dir():
        return
    from memcore.storage.runtime_db import log_hook_error

    log_hook_error(
        runtime_db=paths.runtime_db,
        client=client,
        event=event,
        error_type=error_type,
        missing_fields=missing_fields,
        detail=detail,
    )


@vault_clock
def handle_hook_event(
    client: str,
    event: str,
    raw_stdin: str,
    vault_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    sock_path: Path | None = None,
    use_daemon: bool = True,
    context_renderer: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Process one hook invocation; logs metadata-only errors and always fails open."""
    norm_client = _normalize_client(client)
    paths = VaultPaths.from_dir(vault_dir)
    resolved_event = event

    try:
        if raw_stdin.strip():
            try:
                parsed = json.loads(raw_stdin)
            except json.JSONDecodeError:
                _record_error_safe(paths, norm_client, resolved_event, "JSONDecodeError", detail="invalid json stdin")
                return _empty_response(norm_client, resolved_event)
            if not isinstance(parsed, dict):
                _record_error_safe(paths, norm_client, resolved_event, "TypeError", detail="payload_not_object")
                return _empty_response(norm_client, resolved_event)
            payload: dict[str, Any] = parsed
        else:
            payload = {}

        if resolved_event == "auto":
            resolved_event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()

        if resolved_event not in ("SessionStart", "UserPromptSubmit", "PreInvocation"):
            return _empty_response(norm_client, resolved_event)

        ctx = extract_workspace_context(norm_client, payload, env=env)

        if resolved_event == "SessionStart":
            from memcore.retrieval.tokenizer import is_worker_or_subagent
            if is_worker_or_subagent("", env=env, hook_payload=payload):
                return _empty_response(norm_client, resolved_event)
            render = context_renderer
            if render is None:
                from memcore.state.context_renderer import build_context_text as render
            # Codex limits additionalContext to 10,000 UTF-8 bytes.
            if norm_client == "codex":
                import inspect
                try:
                    inspect.signature(render).bind(paths.root, 5500, max_bytes=9800)
                except (TypeError, ValueError):
                    text = render(paths.root, 5500).encode()[:9800].decode(errors="ignore")
                else:
                    text = render(paths.root, 5500, max_bytes=9800)
            else:
                text = render(paths.root, 5500)
            return _build_response(norm_client, resolved_event, text)

        if resolved_event == "PreInvocation":
            inv_num = payload.get("invocationNum")
            if inv_num is not None and int(inv_num) != 0:
                return _empty_response(norm_client, resolved_event)

        prompt = str(
            payload.get("prompt")
            or payload.get("user_prompt")
            or payload.get("lastUserInput")
            or ""
        ).strip()
        if not prompt:
            if payload and not (norm_client == "antigravity" and resolved_event == "PreInvocation"):
                _record_error_safe(
                    paths,
                    norm_client,
                    resolved_event,
                    "MissingField",
                    missing_fields=["prompt"],
                    detail="empty_or_missing_prompt",
                )
            return _empty_response(norm_client, resolved_event)

        use_v4 = (paths.state_dir / "entities.json").is_file() and paths.index_db.is_file()
        if use_v4:
            from memcore.retrieval.pipeline import run_session_hook_recall_v4

            block = run_session_hook_recall_v4(
                conversation_id=ctx.conversation_key,
                raw_user_input=prompt,
                workspace_paths=ctx.workspace_paths,
                use_daemon=use_daemon,
                profile_dir=paths.root,
                sock_path=sock_path,
                env=env,
                hook_payload=payload,
                client=ctx.client,
            )
        else:
            from memcore.retrieval.recall_core import run_session_hook_recall

            block = run_session_hook_recall(
                conversation_id=ctx.conversation_key,
                raw_user_input=prompt,
                top_k=3,
                timeout=0.25,
                use_daemon=use_daemon,
                profile_dir=paths.root,
                sock_path=sock_path,
                env=env,
                hook_payload=payload,
                client=ctx.client,
                cwd_matched=bool(ctx.workspace_paths),
            )
        return _build_response(norm_client, resolved_event, block)
    except Exception as exc:
        tb = exc.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        loc = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}" if tb else "unknown"
        code = getattr(exc, "sqlite_errorname", "") or getattr(exc, "errno", "")
        _record_error_safe(paths, norm_client, resolved_event, type(exc).__name__, detail=f"{loc}:{code}" if code else loc)
        return _empty_response(norm_client, resolved_event)


def main(
    argv: list[str] | None = None,
    context_renderer: Callable[..., str] | None = None,
) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except (OSError, ValueError):
                    pass
    # The general CLI formatter loads terminal, color and compression support on each turn.
    import getopt
    clients = ("claude", "codex", "antigravity", "agy")
    events = ("SessionStart", "UserPromptSubmit", "PreInvocation", "auto")
    usage = f"hook --client {{{','.join(clients)}}} [--event {{{','.join(events)}}}] [--vault PATH]"
    try:
        opts, rest = getopt.getopt(sys.argv[1:] if argv is None else argv, "h", ["help", "client=", "event=", "vault="])
        args = dict(opts)
        if "--help" in args or "-h" in args:
            print(usage)
            return 0
        client, event = args.get("--client"), args.get("--event", "auto")
        if rest or client not in clients or event not in events:
            raise getopt.GetoptError("invalid hook arguments")
    except getopt.GetoptError:
        print(usage, file=sys.stderr)
        raise SystemExit(2) from None
    try:
        out = handle_hook_event(client, event, sys.stdin.read(), vault_dir=args.get("--vault") or None,
                                context_renderer=context_renderer)
        print(json.dumps(out, ensure_ascii=False))
    except Exception:
        print(json.dumps(_empty_response(_normalize_client(client), event), ensure_ascii=False))
    return 0
