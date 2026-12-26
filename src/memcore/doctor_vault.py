"""Vault text & Git hygiene checks for MemCore doctor."""

from __future__ import annotations

from memcore.timeutil import now_local

import os
import re
import subprocess
from datetime import datetime

from memcore.config import VaultPaths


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
