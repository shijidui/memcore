"""Read-only Codex CLI and DSH (zstd) session log collectors (dynamic home paths)."""

from __future__ import annotations

import glob
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from memcore.collectors.models import (
    INTERNAL_PROMPT_PREFIXES,
    SessionBatch,
    decode_dsh_project,
    filter_and_format_turns,
    message_time,
)

DSH_INTERNAL_WORKSPACE_MARKERS = (".dsh-aik_", "auto_memory")
CODEX_SYSTEM_USER_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<external_ide_context>",
    "<permissions instructions>",
    "<subagent_notification>",
    "<turn_aborted>",
)


def default_codex_glob() -> str:
    return str(Path.home() / ".codex" / "sessions" / "*" / "*" / "*" / "*.jsonl")


def default_codex_imports_path() -> Path:
    return Path.home() / ".codex" / "external_agent_session_imports.json"


def default_dsh_sessions_dir() -> Path:
    return Path.home() / ".dsh" / "sessions"


def _decompress_zstd(path: Path) -> bytes | None:
    """Decompress `.zstd` preferring Python 3.14 stdlib `compression.zstd`, fallback to `zstd` CLI."""
    try:
        from compression import zstd  # type: ignore[import-not-found]

        return zstd.decompress(path.read_bytes())
    except Exception:
        pass
    zstd_bin = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if Path("/opt/homebrew/bin/zstd").is_file() else "")
    if not zstd_bin:
        return None
    proc = subprocess.run([zstd_bin, "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    if proc.returncode != 0 and not proc.stdout:
        return None
    return proc.stdout


def extract_dsh_blocks_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        return "\n".join(t for t in texts if t.strip()).strip()
    return ""


def scan_dsh(
    since_ts: float,
    cursors: dict[str, tuple[float, int, int]],
    verbose: bool = False,
    dsh_sessions_dir: Path | None = None,
    start_after_ts: float | None = None,
) -> list[SessionBatch]:
    batches: list[SessionBatch] = []
    root = dsh_sessions_dir or default_dsh_sessions_dir()
    if not root.is_dir():
        return batches

    for wdir in sorted(root.iterdir()):
        if not wdir.is_dir() or not wdir.name.startswith("--"):
            continue
        if any(marker in wdir.name for marker in DSH_INTERNAL_WORKSPACE_MARKERS):
            continue
        project = decode_dsh_project(wdir.name)
        for sdir in sorted(wdir.iterdir()):
            if not sdir.is_dir():
                continue
            session_file = next(
                (sdir / fn for fn in ("session.v4.jsonl.zstd", "session.v3.jsonl.zstd") if (sdir / fn).is_file()),
                None,
            )
            if session_file is None:
                continue
            try:
                st = session_file.stat()
            except OSError:
                continue
            if st.st_mtime < max(since_ts, start_after_ts or 0.0):
                continue
            source_key = f"dsh:{wdir.name}/{sdir.name}"
            prev = cursors.get(source_key)
            if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
                continue
            start_line = prev[2] if prev else 0
            if prev and st.st_size < prev[1]:
                if verbose:
                    print(f"[dsh] file shrank, skipping {source_key}")
                continue

            raw_bytes = _decompress_zstd(session_file)
            if not raw_bytes:
                continue
            raw_lines = [ln for ln in raw_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            if start_line > len(raw_lines):
                continue

            raw_turns: list[tuple[str, str, str]] = []
            raw_timestamps: list[float | None] = []
            raw_cursors: list[tuple[float, int]] = []
            consumed = start_line
            for idx in range(len(raw_lines)):
                try:
                    rec = json.loads(raw_lines[idx])
                except ValueError:
                    if idx == len(raw_lines) - 1:
                        break
                    consumed = idx + 1
                    continue
                consumed = idx + 1
                kind, data, stamp = rec.get("type"), rec.get("data") or {}, rec.get("time")
                ts_str, epoch = message_time(stamp, milliseconds=True)
                if kind == "user/message":
                    src = data.get("source")
                    if isinstance(src, dict) and src.get("kind") in ("user", "user-question-reply"):
                        txt = extract_dsh_blocks_text(data.get("content"))
                        if txt:
                            if consumed > start_line and txt.lstrip().startswith(INTERNAL_PROMPT_PREFIXES):
                                raw_turns, raw_cursors = [], []
                                break
                            raw_turns.append((ts_str, "user", txt))
                            raw_cursors.append((0.0, consumed))
                            raw_timestamps.append(epoch)
                elif kind == "assistant/message":
                    txt = extract_dsh_blocks_text((data.get("message") or {}).get("content"))
                    if txt:
                        raw_turns.append((ts_str, "assistant", txt))
                        raw_cursors.append((0.0, consumed))
                        raw_timestamps.append(epoch)

            if consumed <= start_line:
                continue
            cleaned, formatted, substantive, cleaned_cursors = filter_and_format_turns(
                raw_turns, "dsh", project, raw_cursors=raw_cursors, after_line=start_line,
                raw_timestamps=raw_timestamps, after_ts=start_after_ts,
            )
            batches.append(
                SessionBatch(
                    source_key=source_key, source_type="dsh", path=str(session_file), project=project,
                    mtime=st.st_mtime, size=st.st_size, last_line=consumed, turns=cleaned,
                    formatted_text=formatted, substantive=substantive, turn_cursors=cleaned_cursors,
                )
            )
    return batches


def _load_codex_imported_ids(imports_path: Path) -> set[str]:
    if not imports_path.is_file():
        return set()
    try:
        data = json.loads(imports_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        for rec in data.get("records") or []:
            if isinstance(rec, dict):
                tid = str(rec.get("imported_thread_id") or "").strip()
                if tid:
                    out.add(tid)
    return out


def _clean_codex_user_piece(s: str) -> str:
    if s.startswith(CODEX_SYSTEM_USER_PREFIXES):
        return ""
    if s.startswith("# Files mentioned by the user:") and "## My request:" in s:
        s = s.split("## My request:", 1)[1].strip()
    return re.sub(r"<image\b[^>]*>[\s\S]*?</image>", "[附图]", s).strip()


def _extract_codex_content_text(content: Any, is_user: bool) -> str:
    if isinstance(content, str):
        s = content.strip()
        return _clean_codex_user_piece(s) if is_user else s
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for blk in content:
        if not isinstance(blk, dict) or str(blk.get("type") or "") not in ("input_text", "output_text", "text"):
            continue
        txt = blk.get("text")
        if not isinstance(txt, str) or not txt.strip():
            continue
        s = _clean_codex_user_piece(txt.strip()) if is_user else txt.strip()
        if s:
            parts.append(s)
    return "\n".join(parts).strip()


def scan_codex(
    since_ts: float,
    cursors: dict[str, tuple[float, int, int]],
    codex_glob: str | None = None,
    imports_path: Path | None = None,
    verbose: bool = False,
    start_after_ts: float | None = None,
) -> list[SessionBatch]:
    batches: list[SessionBatch] = []
    pattern = codex_glob or default_codex_glob()
    imported_ids = _load_codex_imported_ids(imports_path or default_codex_imports_path())

    for path_str in sorted(glob.glob(pattern)):
        path = Path(path_str)
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < max(since_ts, start_after_ts or 0.0):
            continue
        m_uuid = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", path.stem)
        thread_id = m_uuid.group(1) if m_uuid else path.stem
        if thread_id in imported_ids:
            continue
        source_key = f"codex:{thread_id}"
        prev = cursors.get(source_key)
        if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
            continue
        start_line = prev[2] if prev else 0
        if prev and st.st_size < prev[1]:
            if verbose:
                print(f"[codex] file shrank, skipping {source_key}")
            continue

        try:
            raw_lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        if start_line > len(raw_lines):
            continue

        project = ""
        is_subagent_or_imported = False
        for h_idx in range(min(12, len(raw_lines))):
            try:
                h_rec = json.loads(raw_lines[h_idx])
            except ValueError:
                continue
            h_type, h_pl = h_rec.get("type"), h_rec.get("payload") or {}
            if h_type == "session_meta" and isinstance(h_pl, dict):
                sid = str(h_pl.get("id") or h_pl.get("session_id") or "")
                src_field, tsrc_field = h_pl.get("source"), h_pl.get("thread_source")
                if (
                    sid in imported_ids
                    or isinstance(src_field, dict)
                    or "subagent" in str(src_field or "").lower()
                    or "subagent" in str(tsrc_field or "").lower()
                ):
                    is_subagent_or_imported = True
                    break
                cwd = h_pl.get("cwd")
                _, meta_ts = message_time(h_rec.get("timestamp"))
                in_window = start_after_ts is None or (meta_ts is not None and meta_ts >= start_after_ts)
                if in_window and isinstance(cwd, str) and cwd.strip():
                    project = Path(cwd.strip()).name
            elif h_type == "response_item" and isinstance(h_pl, dict) and h_pl.get("role") == "developer":
                dev_txt = _extract_codex_content_text(h_pl.get("content"), is_user=False)
                if "<multi_agent_role>" in dev_txt and "You are `/" in dev_txt and "You are `/root`" not in dev_txt:
                    is_subagent_or_imported = True
                    break

        if is_subagent_or_imported:
            continue

        raw_turns: list[tuple[str, str, str]] = []
        raw_timestamps: list[float | None] = []
        raw_cursors: list[tuple[float, int]] = []
        consumed = start_line
        for idx in range(len(raw_lines)):
            try:
                rec = json.loads(raw_lines[idx])
            except ValueError:
                if idx == len(raw_lines) - 1:
                    break
                consumed = idx + 1
                continue
            consumed = idx + 1
            if rec.get("type") != "response_item":
                continue
            pl = rec.get("payload") or {}
            if not isinstance(pl, dict) or pl.get("type") != "message":
                continue
            role = pl.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = _extract_codex_content_text(pl.get("content"), is_user=(role == "user"))
            if not txt:
                continue
            if consumed > start_line and role == "user" and txt.lstrip().startswith(INTERNAL_PROMPT_PREFIXES):
                raw_turns, raw_cursors = [], []
                break
            ts_str, epoch = message_time(rec.get("timestamp"))
            raw_turns.append((ts_str, role, txt))
            raw_cursors.append((0.0, consumed))
            raw_timestamps.append(epoch)

        if consumed <= start_line:
            continue
        cleaned, formatted, substantive, cleaned_cursors = filter_and_format_turns(
            raw_turns, "codex", project or thread_id[:8], raw_cursors=raw_cursors, after_line=start_line,
            raw_timestamps=raw_timestamps, after_ts=start_after_ts,
        )
        batches.append(
            SessionBatch(
                source_key=source_key, source_type="codex", path=path_str, project=project or thread_id[:8],
                mtime=st.st_mtime, size=st.st_size, last_line=consumed, turns=cleaned,
                formatted_text=formatted, substantive=substantive, turn_cursors=cleaned_cursors,
            )
        )
    return batches
