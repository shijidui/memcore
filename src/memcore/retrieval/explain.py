"""Full Layer 0..5 retrieval explainability formatter (`memcore explain`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from memcore.retrieval.pipeline import format_recall_block_v4, retrieve_v4


def format_explain_report(query: str, cwd: str, result: dict[str, Any]) -> str:
    pctx = result.get("policy_ctx")
    trace = result.get("trace") or {}
    hits = result.get("hits") or []

    lines: list[str] = [
        f"=== MemCore Explain ===",
        f"Query : {query}",
        f"CWD   : {cwd or '(none)'}",
        f"Mode  : {result.get('mode')} | elapsed_ms={result.get('elapsed_ms')}ms | rerank_ms={result.get('rerank_ms')}ms",
        "",
        "[Layer 0] Skip & Orthogonal Signals",
        f"  skip_reason     : {result.get('skip_reason') or 'none'}",
    ]
    if pctx is not None:
        lines.append(f"  retrieval_mode={pctx.retrieval_mode} cwd_unmatched={pctx.cwd_unmatched}")
        if trace.get("daemon_protocol_mismatch"):
            lines.append("  daemon_protocol_mismatch=True")
        lines.extend(
            [
                f"  signal_P        : has_personal_or_decision={pctx.has_personal_or_decision} (emotion={pctx.has_emotion_signal})",
                f"  signal_E        : matched={list(pctx.matched_entities)} (query={list(pctx.query_entities)}, cwd={list(pctx.cwd_entities)}, sliding={list(pctx.sliding_entities)})",
            ]
        )
    if trace.get("short_circuit"):
        lines.append(f"  short_circuit   : {trace['short_circuit']} (0 SQLite, 0 Daemon, 0 Reranker)")

    q_toks = result.get("query_tokens") or []
    lines.extend(
        [
            "",
            f"[Layer 1] Tokens ({len(q_toks)}): {' '.join(q_toks[:20])}" + (" ..." if len(q_toks) > 20 else ""),
            f"  route_hits      : vec={trace.get('vec_hits', 0)}, bm25={trace.get('bm25_hits', 0)}, entity={trace.get('entity_hits', 0)}",
        ]
    )

    rrf_top = trace.get("rrf_top12") or []
    if rrf_top:
        lines.append(f"[Layer 2] RRF Top-{len(rrf_top)}:")
        for item in rrf_top[:6]:
            lines.append(f"  - {item['mem_id']} rrf={item['rrf']:.5f} vec={item['vec_sim']:.3f}")

    pol = trace.get("policy") or []
    if pol:
        kept = [p for p in pol if p.get("allowed")]
        blocked = [p for p in pol if not p.get("allowed")]
        lines.append(f"[Pre-Rerank 2D Policy] kept={len(kept)} pruned={len(blocked)}")
        for p in pol[:8]:
            mark = "ALLOW" if p.get("allowed") else "BLOCK"
            lines.append(f"  - [{mark}] {p['mem_id']} ({p.get('memory_type')}) -> {p.get('reason')}")

    lines.append(f"\n[Layer 3..5 Final Hits] count={len(hits)}")
    for idx, h in enumerate(hits, 1):
        rr_s = f" rerank={h['rerank_score']:.3f}" if h.get("rerank_score") is not None else ""
        lines.append(
            f"  {idx}. ({h['fused']:.3f}{rr_s} vec={h['vec_sim']:.3f} bm25={h['bm25_norm']:.3f}/{h['bm25_hits']}) "
            f"[{h['doc_date']}·{h['memory_type']}] {h['mem_id']} ({h.get('policy_reason', '')})"
        )
        lines.append(f"     {h['text'][:120]}")

    block = format_recall_block_v4(hits)
    if block:
        lines.extend(["", "[Rendered Injection Block]", block])
    return "\n".join(lines)


def run_explain(
    query: str,
    cwd: str = "",
    vault_dir: Path | str | None = None,
    sock_path: Path | None = None,
    use_daemon: bool = True,
    use_reranker: bool = True,
    as_json: bool = False,
    mode: str = "hook",
) -> str:
    ws = [cwd] if cwd else []
    res = retrieve_v4(
        query=query, retrieval_mode=mode,
        profile_dir=vault_dir,
        workspace_paths=ws,
        use_daemon=use_daemon,
        use_reranker=use_reranker,
        sock_path=sock_path,
    )
    if as_json:
        out = dict(res)
        if out.get("policy_ctx") is not None:
            pctx = out["policy_ctx"]
            out["policy_ctx"] = {
                "retrieval_mode": pctx.retrieval_mode, "cwd_unmatched": pctx.cwd_unmatched,
                "has_personal_or_decision": pctx.has_personal_or_decision,
                "has_emotion_signal": pctx.has_emotion_signal,
                "query_entities": list(pctx.query_entities),
                "cwd_entities": list(pctx.cwd_entities),
                "sliding_entities": list(pctx.sliding_entities),
                "matched_entities": list(pctx.matched_entities),
            }
        return json.dumps(out, ensure_ascii=False, indent=2)
    return format_explain_report(query, cwd, res)
