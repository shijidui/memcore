"""Human-readable bilingual (EN/ZH) CLI formatters. Never used when --json is passed."""

from __future__ import annotations

import os
from typing import Any


def resolve_lang(lang: str = "auto") -> str:
    val = (lang or "auto").strip().lower()
    if val in ("en", "zh"):
        return val
    for key in ("MEMCORE_LANG", "LC_ALL", "LANG"):
        env = os.environ.get(key, "").strip().lower()
        if env.startswith("zh"):
            return "zh"
        if env.startswith("en"):
            return "en"
    return "en"


def _fmt_init(res: dict[str, Any], zh: bool) -> str:
    vault = res.get("vault", "")
    status = res.get("status", "")
    model = res.get("model") or {}
    lines = [
        f"✓ {'记忆库已初始化' if zh else 'MemCore vault initialized'} ({status})"
        if status != "preserved"
        else f"✓ {'已有记忆库已保留（未覆盖）' if zh else 'Existing MemCore vault preserved'}",
        f"  {'目录' if zh else 'Vault'}: {vault}",
        f"  {'向量模型' if zh else 'Embeddings'}: {'已安装本地模型' if zh else 'local model installed'}"
        if model.get("installed")
        else f"  {'向量模型' if zh else 'Embeddings'}: {'轻量词法模式（可稍后安装）' if zh else 'lexical mode (optional model not installed)'}",
        "",
        "下一步:" if zh else "Next steps:",
        f'  1. memcore remember "Prefer concise answers" --vault "{vault}"',
        f'  2. memcore search "concise" --vault "{vault}"',
        f'  3. memcore ui --vault "{vault}" --no-daemon',
    ]
    return "\n".join(lines)


def _fmt_setup(res: dict[str, Any], zh: bool) -> str:
    vault = res.get("vault", "")
    steps = res.get("steps_completed") or []
    lines = [
        f"✓ {'MemCore 快速引导已完成' if zh else 'MemCore setup complete'}",
        f"  {'记忆库目录' if zh else 'Vault'}: {vault}",
        f"  {'已完成步骤' if zh else 'Steps'}: {', '.join(steps) if steps else 'none'}",
    ]
    if mem := res.get("first_memory"):
        lines.append(
            f"  {'首条记忆' if zh else 'First memory'}: {mem.get('mem_id')} ({mem.get('doc_path')})"
        )
    if onboard := res.get("onboard"):
        changed = onboard.get("changed") or []
        lines.append(
            f"  {'客户端接入' if zh else 'Clients'}: {onboard.get('status')} ({len(changed)} {'个文件更新' if zh else 'files updated'})"
        )
    lines.append("")
    lines.append("推荐下一步:" if zh else "Next steps:")
    for cmd in res.get("next_steps") or []:
        lines.append(f"  {cmd}")
    return "\n".join(lines)


def _fmt_onboard(res: dict[str, Any], zh: bool) -> str:
    status = res.get("status", "")
    changed = res.get("changed") or []
    lines = [
        f"✓ {'客户端与调度配置已处理' if zh else 'Client onboarding complete'} ({status})",
        f"  {'更新文件数' if zh else 'Changed files'}: {len(changed)}",
        f"  {'调度目标' if zh else 'Scheduler target'}: {res.get('scheduler_target', 'none')}",
    ]
    if recall := res.get("recall"):
        lines.append(
            f"  {'沙盒召回验证' if zh else 'Sandbox recall check'}: {'通过' if zh else 'PASS'} ({recall.get('elapsed_seconds')}s)"
        )
    if res.get("mcp"):
        lines.append("  " + ("已生成 MCP 配置片段（加 --json 查看完整 JSON）" if zh else "MCP snippet ready (pass --json for raw JSON)"))
    return "\n".join(lines)


def _fmt_import(res: dict[str, Any], zh: bool) -> str:
    status = res.get("status", "")
    lines = [
        f"✓ {'历史导入结果' if zh else 'Import summary'} ({status})",
        f"  {'扫描会话' if zh else 'Scanned'}: {res.get('scanned_sessions', 0)} | "
        f"{'有效会话' if zh else 'Substantive'}: {res.get('substantive_sessions', 0)} | "
        f"{'预计批次' if zh else 'Batches'}: {res.get('packed_batches', 0)}",
        f"  {'预计字符/Token' if zh else 'Estimated chars/tokens'}: {res.get('estimated_chars', 0)} / {res.get('estimated_tokens', 0)}",
        f"  {'游标推进' if zh else 'Cursors advanced'}: {res.get('cursors_advanced', 0)}",
    ]
    if res.get("status") == "dry_run":
        lines.append("  " + ("当前为只读预览，不会写入或调用模型；确认后加 --apply 执行。" if zh else "Preview only (zero writes / zero LLM calls). Pass --apply after authorizing an LLM."))
    return "\n".join(lines)


def _fmt_remember(res: dict[str, Any], zh: bool) -> str:
    replayed = bool(res.get("idempotent_replay"))
    header = (
        ("✓ 同幂等键记录已存在（未重复写入）" if zh else "✓ Idempotent replay — existing memory returned")
        if replayed
        else ("✓ 已保存并同步索引" if zh else "✓ Memory saved and indexed")
    )
    lines = [
        header,
        f"  ID    : {res.get('mem_id')}",
        f"  {'文件' if zh else 'File'}  : {res.get('doc_path')} ({res.get('memory_type')})",
    ]
    if res.get("title"):
        lines.append(f"  {'标题' if zh else 'Title'} : {res.get('title')}")
    lines.append(f"  {'内容' if zh else 'Fact'}  : {res.get('fact')}")
    return "\n".join(lines)


def _fmt_search(res: dict[str, Any], zh: bool) -> str:
    hits = res.get("hits") or []
    mode = res.get("mode", "explicit")
    trace = res.get("trace") or {}
    lines = [
        f"{'检索模式' if zh else 'Mode'}: {mode} ({trace.get('mode', 'unknown')}, {trace.get('elapsed_ms', 0)}ms) · "
        f"{'命中' if zh else 'Hits'}: {len(hits)}"
    ]
    if deg := res.get("degraded_reason"):
        lines.append(f"! {'降级提示' if zh else 'Notice'}: {deg}")
    if res.get("cwd_unmatched"):
        lines.append("! " + ("工作目录未匹配已登记项目，已按通用范围搜索。" if zh else "Workspace path unmatched; searched general scope."))
    if res.get("uncertain") and hits:
        note = "相近参考，未确认匹配" if zh else "Related reference — match unconfirmed"
        if res.get("uncertainty_reason") == "unmatched_identifier":
            note += "（结果中未出现完整查询编号）" if zh else " (exact identifier not found in hits)"
        lines.append(f"~ {note}")
    if not hits:
        reason = res.get("empty_reason") or "no_match"
        msg_map = {
            "privacy": ("包含隐私跳过口令，已跳过检索。" if zh else "Skipped due to privacy marker."),
            "no_index": ("尚未建立索引，请先运行 `memcore sync` 或 `memcore remember`。" if zh else "Search index missing. Run `memcore sync` or `memcore remember` first."),
            "index_unsynced": ("存在观察记录但索引为空，请运行 `memcore sync`。" if zh else "Observation files exist but index is empty. Run `memcore sync`."),
            "policy_blocked": ("Hook 策略跳过通用问题；可改用 `--mode explicit` 显式检索。" if zh else "Hook policy skipped generic query. Retry with `--mode explicit`."),
            "daemon_timeout": ("语义服务超时且无词法命中。" if zh else "Semantic daemon timed out with no lexical matches."),
            "no_match": ("未命中匹配记忆。" if zh else "No matching memories found."),
        }
        lines.append("  " + msg_map.get(reason, msg_map["no_match"]))
        return "\n".join(lines)

    for idx, h in enumerate(hits, 1):
        title = f"[{h['title']}] " if h.get("title") else ""
        ents = f" ({','.join(h['entity_ids'])})" if h.get("entity_ids") else ""
        lines.append(
            f"  {idx}. [{h.get('doc_date')} · {h.get('memory_type', 'fact')} · {float(h.get('fused', 0.0)):.2f}] "
            f"{title}{h.get('fact', '')}{ents}  #{h.get('mem_id')}"
        )
    return "\n".join(lines)


def format_result(command: str, result: dict[str, Any], lang: str = "auto") -> str:
    zh = resolve_lang(lang) == "zh"
    if not result.get("ok", True):
        reason = result.get("reason") or result.get("error") or result.get("status") or "error"
        lines = [f"✗ {'操作失败' if zh else 'Error'}: {reason}"]
        if steps := result.get("steps_completed"):
            lines.append(f"  {'已完成步骤' if zh else 'Completed before error'}: {', '.join(steps)}")
        return "\n".join(lines)
    fn = {
        "init": _fmt_init,
        "setup": _fmt_setup,
        "onboard": _fmt_onboard,
        "import": _fmt_import,
        "remember": _fmt_remember,
        "search": _fmt_search,
    }.get(command)
    if fn is not None:
        return fn(result, zh)
    import json
    return json.dumps(result, ensure_ascii=False, indent=2)
