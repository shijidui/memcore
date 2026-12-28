"""Session state and deduplication for automatic Hook retrieval."""
from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, load_config
from memcore.privacy import privacy_policy
from memcore.retrieval.policy import PolicyContext
from memcore.retrieval.postprocess import (
    render_recall_block, parse_injected_window, parse_sliding_entities,
    update_injected_window, update_sliding_entities,
)
from memcore.retrieval.tokenizer import (
    ANAPHORA_RE, build_contextual_query, extract_clean_query, is_worker_or_subagent, skip_query_reason,
)
from memcore.retrieval.visibility import safe_anchor
from memcore.storage.runtime_db import RuntimeSession
from memcore.timeutil import vault_clock


def _is_short_anaphora(text: str) -> bool:
    return len(re.sub(r"\s+", "", text or "")) <= 32 and bool(ANAPHORA_RE.search(text or ""))


@vault_clock
def run_session_hook_recall_v4(
    conversation_id: str,
    raw_user_input: str,
    workspace_paths: Sequence[str] = (),
    top_k: int | None = None,
    timeout: float | None = None,
    use_daemon: bool = True,
    use_reranker: bool | None = None,
    profile_dir: Path | str | None = None,
    sock_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
    client: str = "",
    now_ts: float | None = None,
) -> str:
    """V4 session-aware hook recall with <=2 SQLite connects, rolling topic_anchor & /compact dedup."""
    t0 = time.perf_counter()
    if not raw_user_input or not raw_user_input.strip() or not privacy_policy(raw_user_input).retrieve:
        return ""
    paths = VaultPaths.from_dir(profile_dir)
    if not paths.index_db.is_file():
        return ""

    cfg = load_config(paths)
    ret_cfg = cfg.get("retrieval") or {}
    win_minutes = int(ret_cfg.get("dedup_window_minutes", 30))
    win_turns = int(ret_cfg.get("dedup_window_turns", 8))

    cur_ts = time.time() if now_ts is None else float(now_ts)
    conv_id = (conversation_id or "").strip()
    eff_client = client or (conv_id.split(":", 1)[0].strip().lower() if ":" in conv_id else "")

    with RuntimeSession(paths.runtime_db, timeout=0.25, busy_ms=120) as rt:
        if is_worker_or_subagent(raw_user_input, env=env, hook_payload=hook_payload):
            rt.insert_recall_log("skipped", "worker", (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client)
            rt.commit()
            return ""

        clean_q = extract_clean_query(raw_user_input)
        reason = skip_query_reason(clean_q, env=env, hook_payload=hook_payload)
        if reason:
            rt.insert_recall_log("skipped", reason, (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client)
            rt.commit()
            return ""

        input_hash = hashlib.sha256(clean_q.encode("utf-8")).hexdigest()
        turn_seq, topic_anchor = 1, ""
        window_map: dict[str, list[Any]] = {}
        suppressed_ids: set[str] = set()
        slide_hist: list[list[str]] = []
        slide_flat: list[str] = []

        if conv_id:
            prev = rt.get_dedup(conv_id)
            if prev:
                if prev["last_input_hash"] == input_hash and 0 <= cur_ts - prev["updated_at"] < win_minutes * 60:
                    rt.insert_recall_log(
                        "skipped", "duplicate_input", (time.perf_counter() - t0) * 1000.0, 0, "", 0.0, client=eff_client
                    )
                    rt.commit()
                    return ""
                turn_seq = prev["turn_seq"] + 1
                if not 0 <= cur_ts - prev["updated_at"] < win_minutes * 60:
                    prev["topic_anchor"] = ""
                    prev["sliding_entities_json"] = "[]"
                    prev["injected_window_json"] = "{}"
                topic_anchor = safe_anchor(prev["topic_anchor"])
                window_map, suppressed_ids = parse_injected_window(
                    prev["injected_window_json"], cur_ts, turn_seq,
                    window_minutes=win_minutes, window_turns=win_turns,
                )
                slide_hist, slide_flat = parse_sliding_entities(prev["sliding_entities_json"])

        # Expand retrieval & policy signals with recent topic_anchor ONLY for short anaphora queries.
        is_anaph = _is_short_anaphora(clean_q) and bool(topic_anchor)
        eff_q = build_contextual_query(clean_q, topic_anchor) if is_anaph else clean_q
        import memcore.retrieval.pipeline as _pipe
        res = _pipe.retrieve_v4(
            query=eff_q, policy_query=eff_q if is_anaph else clean_q, profile_dir=paths.root,
            workspace_paths=workspace_paths, sliding_entities=slide_flat, top_k=top_k, use_daemon=use_daemon,
            use_reranker=use_reranker, sock_path=sock_path, exclude_ids=suppressed_ids,
            timeout=timeout, env=env, hook_payload=hook_payload,
        )
        hits: list[dict[str, Any]] = res["hits"]
        block, shown = render_recall_block(hits)
        hits = [h for h in hits if h["mem_id"] in shown]
        pctx: PolicyContext | None = res["policy_ctx"]
        cur_ents = list(pctx.query_entities) + list(pctx.cwd_entities) if pctx is not None else []
        cwd_matched = bool(pctx and pctx.cwd_entities)

        # Rolling topic_anchor: update whenever a substantive non-anaphora query (>=10 non-ws chars) arrives
        nonws_len = len(re.sub(r"\s+", "", clean_q))
        if (nonws_len >= 10 and not _is_short_anaphora(clean_q)) or not topic_anchor:
            topic_anchor = safe_anchor(clean_q)

        if conv_id:
            new_win_json = update_injected_window(window_map, shown, cur_ts, turn_seq)
            new_slide_json = update_sliding_entities(slide_hist, cur_ents, window=3)
            rt.upsert_dedup(
                conversation_id=conv_id, turn_seq=turn_seq, last_input_hash=input_hash,
                topic_anchor=topic_anchor, injected_ids=",".join(shown),
                sliding_entities_json=new_slide_json, injected_window_json=new_win_json, updated_at=cur_ts,
            )

        rt.insert_recall_log(
            mode=res["mode"], skip_reason=res["skip_reason"],
            elapsed_ms=(time.perf_counter() - t0) * 1000.0, hit_count=len(hits),
            hit_ids=",".join(h["mem_id"] for h in hits),
            top_fused=max((float(h["fused"]) for h in hits), default=0.0),
            client=eff_client, cwd_matched=cwd_matched,
            policy_pruned=int(res["policy_pruned"]), rerank_ms=float(res["rerank_ms"]),
        )
        rt.commit()
        return block
