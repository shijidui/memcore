"""Vault text & Git hygiene checks for MemCore doctor."""

from __future__ import annotations

from memcore.timeutil import now_local

import os
import re
import subprocess
from datetime import datetime

from memcore.config import VaultPaths, connect_sqlite_ro
import getopt
import json
from typing import Any


def check_working_md(paths: VaultPaths) -> tuple[str, str]:
    if not paths.working_md.is_file():
        return "FAIL", "working.md missing"
    txt = paths.working_md.read_text(encoding="utf-8").strip()
    chars = len(txt)
    req_secs = (
        "## 近期主线与进展",
        "## 近期在纠结的事 / 待定决策",
        "## 近期承诺与 DDL",
        "## 近期情绪、作息与生活片段",
    )
    missing = [s for s in req_secs if s not in txt]
    if missing:
        return "FAIL", f"missing sections: {missing}"
    if chars > 3000:
        return "FAIL", f"chars={chars} (>3000)"
    if chars > 2200:
        return "WARN", f"chars={chars} (>2200)"
    return "PASS", f"chars={chars}, sections=4/4"


def check_profile_freshness(paths: VaultPaths) -> tuple[str, str]:
    if not paths.profile_md.is_file():
        return "FAIL", "PROFILE.md missing"
    txt = paths.profile_md.read_text(encoding="utf-8")
    today_d = now_local().date()
    matches = list(re.finditer(r"^##\s+(\d+)\b.*$", txt, re.MULTILINE))
    sec_ages: list[tuple[int, str, int]] = []
    for i, m in enumerate(matches):
        sec_num = int(m.group(1))
        if sec_num in (2, 8, 9):
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(txt)
        dates = re.findall(r"最后核实\s*(\d{4}-\d{2}-\d{2})", txt[m.start() : end])
        if dates:
            latest_d = max(datetime.strptime(d, "%Y-%m-%d").date() for d in dates)
            sec_ages.append((sec_num, latest_d.isoformat(), (today_d - latest_d).days))
    if not sec_ages:
        return "WARN", "no per-section verification dates found"
    oldest_sec, oldest_d, oldest_age = max(sec_ages, key=lambda x: x[2])
    expired = [f"§{s}({age}d)" for s, _, age in sec_ages if age > 90]
    detail = f"checked={len(sec_ages)} sections, oldest=§{oldest_sec}({oldest_d}, {oldest_age}d ago)"
    if expired:
        return "WARN", f"{detail}; expired(>90d)={','.join(expired)}"
    return "PASS", detail


def has_local_embed_model(paths: VaultPaths) -> bool:
    model_dir = paths.embed_model_dir
    return (model_dir / "model_quantized.onnx").is_file() and (model_dir / "tokenizer.json").is_file()


def classify_sqlite_index_health(
    paths: VaultPaths,
    *,
    ver: int,
    active: int,
    inactive: int,
    unembedded: int,
    corrupt_vec: int,
    fts_cnt: int,
    file_rev: int,
    meta_rev: int,
    file_ssot: int,
    meta_ssot: int,
    wal_bytes: int,
    use_daemon: bool = True,
) -> tuple[str, str]:
    embedded = max(0, active - unembedded)
    drift = fts_cnt != active or file_rev != meta_rev or file_ssot != meta_ssot or wal_bytes > 0
    mode_tag = ""
    if not use_daemon and corrupt_vec == 0:
        if unembedded > 0:
            mode_tag = " mode=partial_lexical" if (has_local_embed_model(paths) or embedded > 0) else " mode=lexical"
        elif active == 0 and not has_local_embed_model(paths):
            mode_tag = " mode=lexical"
    extra = f" corrupt_vec={corrupt_vec}" if corrupt_vec > 0 else ""
    detail = (
        f"v{ver} active={active} inactive={inactive} unembedded={unembedded}{extra} "
        f"fts={fts_cnt} index_rev={file_rev}/{meta_rev} ssot_rev={file_ssot}/{meta_ssot} "
        f"wal={wal_bytes}B{mode_tag}"
    )
    if corrupt_vec > 0 or (use_daemon and unembedded > 0):
        return "FAIL", detail
    if mode_tag == " mode=partial_lexical" or drift:
        return "WARN", detail
    return "PASS", detail


def check_legacy_sqlite_index(paths: VaultPaths, *, use_daemon: bool = True) -> tuple[str, str]:
    conn = connect_sqlite_ro(paths.legacy_db, timeout=1.0, busy_ms=500)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(chunks)")}
        bad = (
            "(typeof(vec) != 'blob' OR typeof(dim) != 'integer' OR dim <= 0 OR length(vec) != dim*4)"
            if "dim" in cols else "(typeof(vec) != 'blob' OR length(vec) = 0 OR length(vec) % 4 != 0)"
        )
        total = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        unembedded = conn.execute(f"SELECT count(*) FROM chunks WHERE vec IS NULL OR {bad}").fetchone()[0]
        corrupt = conn.execute(f"SELECT count(*) FROM chunks WHERE vec IS NOT NULL AND {bad}").fetchone()[0]
        fts_cnt = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
    finally:
        conn.close()
    extra = f" corrupt_vec={corrupt}" if corrupt > 0 else ""
    msg = (f"legacy memory.sqlite chunks={total} unembedded={unembedded}{extra} fts={fts_cnt}. "
           'Automatic Hook injection unavailable without verifiable sources/status. Back up first. '
           'For a single DB only, set V to this vault and run memcore migrate-db --vault "$V" once, '
           'then memcore doctor --vault "$V" --no-daemon.')
    semantic = use_daemon or has_local_embed_model(paths)
    return ("FAIL" if (corrupt > 0 or (unembedded > 0 and semantic)) else "WARN"), msg


def _skip_ws(s: str, i: int) -> int:
    n = len(s)
    while i < n and s[i] in " \t\r\n":
        i += 1
    return i


def _skip_json_string(s: str, i: int) -> int:
    n = len(s)
    if i >= n or s[i] != '"':
        raise ValueError("Expected string")
    i += 1
    while i < n:
        ch = s[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("Unterminated escape")
            esc = s[i + 1]
            if esc == "u":
                if i + 6 > n or not all(c in "0123456789abcdefABCDEF" for c in s[i + 2 : i + 6]):
                    raise ValueError("Invalid unicode escape")
                i += 6
            elif esc in '"\\/bfnrt':
                i += 2
            else:
                raise ValueError("Invalid escape")
        elif ch == '"':
            return i + 1
        elif ord(ch) < 0x20:
            raise ValueError("Unescaped control char")
        else:
            i += 1
    raise ValueError("Unterminated string")


def _skip_json_value(s: str, i: int, depth: int = 0) -> int:
    if depth > 64:
        raise ValueError("JSON nesting too deep")
    i = _skip_ws(s, i)
    n = len(s)
    if i >= n:
        raise ValueError("Unexpected EOF")
    ch = s[i]
    if ch == '"':
        return _skip_json_string(s, i)
    if ch == "[":
        i = _skip_ws(s, i + 1)
        if i < n and s[i] == "]":
            return i + 1
        while True:
            i = _skip_ws(s, _skip_json_value(s, i, depth + 1))
            if i < n and s[i] == ",":
                i += 1
            elif i < n and s[i] == "]":
                return i + 1
            else:
                raise ValueError("Malformed JSON array")
    if ch == "{":
        i = _skip_ws(s, i + 1)
        if i < n and s[i] == "}":
            return i + 1
        while True:
            i = _skip_ws(s, _skip_json_string(s, _skip_ws(s, i)))
            if i >= n or s[i] != ":":
                raise ValueError("Expected ':'")
            i = _skip_ws(s, _skip_json_value(s, i + 1, depth + 1))
            if i < n and s[i] == ",":
                i += 1
            elif i < n and s[i] == "}":
                return i + 1
            else:
                raise ValueError("Malformed JSON object")
    start = i
    while i < n and s[i] not in ",}] \t\r\n":
        i += 1
    tok = s[start:i]
    if tok not in ("true", "false", "null") and not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", tok):
        raise ValueError("Invalid JSON literal")
    return i


def extract_json_object_key(text: str, wanted_keys: tuple[str, ...]) -> tuple[str | None, Any]:
    """Scan a top-level JSON object and decode ONLY requested key(s); skip all other values unparsed."""
    dec = json.JSONDecoder()
    n, i = len(text), _skip_ws(text, 0)
    if i >= n or text[i] != "{":
        raise ValueError("Expected JSON object")
    i = _skip_ws(text, i + 1)
    found: dict[str, Any] = {}
    if i < n and text[i] == "}":
        i += 1
    else:
        while True:
            key, i = dec.raw_decode(text, i)
            if not isinstance(key, str):
                raise ValueError("Expected string key")
            i = _skip_ws(text, i)
            if i >= n or text[i] != ":":
                raise ValueError("Expected ':'")
            i = _skip_ws(text, i + 1)
            if key in wanted_keys:
                val, i = dec.raw_decode(text, i)
                found[key] = val
            else:
                i = _skip_json_value(text, i)
            i = _skip_ws(text, i)
            if i < n and text[i] == ",":
                i = _skip_ws(text, i + 1)
                continue
            if i < n and text[i] == "}":
                i += 1
                break
            raise ValueError("Expected ',' or '}'")
    if text[i:].strip():
        raise ValueError("Malformed JSON object")
    for k in wanted_keys:
        if k in found:
            return k, found[k]
    return None, None


def parse_hook_options(hook_args: list[str]) -> dict[str, str] | None:
    """Match `memcore.hooks.cli` getopt parsing exactly; reject help, duplicates, abbreviations, or extra args."""
    try:
        opts, rest = getopt.getopt(hook_args, "h", ["help", "client=", "event=", "vault="])
    except getopt.GetoptError:
        return None
    if rest:
        return None
    found: dict[str, str] = {}
    for key, val in opts:
        if key in ("-h", "--help") or key in found:
            return None
        found[key] = val
    return found


def check_git_backup(paths: VaultPaths) -> tuple[str, str]:
    env = os.environ.copy()
    st = subprocess.run(
        ["git", "-C", str(paths.root), "status", "--porcelain"],
        capture_output=True, text=True, check=False, env=env,
    )
    if st.returncode != 0:
        return "WARN", "not a git repository"
    dirty = [ln for ln in st.stdout.splitlines() if ln.strip()]
    rem = subprocess.run(
        ["git", "-C", str(paths.root), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False, env=env,
    )
    if rem.returncode != 0:
        return "WARN", f"dirty={len(dirty)}, origin=not configured"
    origin_url = rem.stdout.strip()
    if dirty:
        return "WARN", f"dirty={len(dirty)}, origin={origin_url}"
    return "PASS", f"clean, origin={origin_url}"
