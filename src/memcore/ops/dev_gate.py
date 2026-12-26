"""Pure Git and managed-data gates."""
from __future__ import annotations

from memcore.ops.git_sync import is_managed_text_path


def evaluate_managed_data_guard(paths: list[str], *, allow_managed_dirty: bool = False) -> tuple[str, str]:
    dirty = [p for p in paths if is_managed_text_path(p)]
    if dirty and not allow_managed_dirty:
        preview = ", ".join(dirty[:5]) + (f" (+{len(dirty) - 5} more)" if len(dirty) > 5 else "")
        return "FAIL", f"uncommitted personal managed data touched: {preview}"
    if dirty:
        return "WARN", f"managed data dirty allowed explicitly ({len(dirty)} files)"
    return "PASS", "0 managed personal data files modified"


def evaluate_release_git_state(
    *, is_worktree: bool, branch: str, dirty_paths: list[str], ahead_count: int | None
) -> tuple[str, str]:
    issues: list[str] = []
    if is_worktree:
        issues.append("running inside linked worktree (run --release on main repo)")
    if branch != "main":
        issues.append(f"branch={branch or 'DETACHED'} (expected main)")
    if dirty_paths:
        issues.append(f"dirty_worktree={len(dirty_paths)}")
    if ahead_count is None:
        issues.append("upstream tracking missing")
    elif ahead_count > 0:
        issues.append(f"unpushed_commits={ahead_count}")
    return ("FAIL", "; ".join(issues)) if issues else ("PASS", "branch=main dirty=0 ahead=0")
