"""End-to-end M2 offline/online ingest pipeline orchestrator.

Flow:
  1. FinOps daily prompt-token circuit breaker (`check_daily_token_budget <= 200k`)
  2. Privacy turn strip & PII redaction (`redact.py`)
  3. 24,000-char 2-turn overlap slicing & committed-span skip (`slicer.py`)
  4. Optimistic `FileSnapshotGuard` BEFORE slow LLM calls (zero lock held during LLM)
  5. Stage 1 Extract -> Stage 2 Verify (3-gate, Fail-Closed NLI) -> Stage 3 Reconcile
  6. Bounded L1 `working.json` -> `working.md` state transition
  7. Lock-guarded `FourStepCommitter` atomic commit (Step 1..4)
"""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths
from memcore.ingest.extractor import Stage1FailClosedError, compact_working_for_stage1
from memcore.ingest.requests import InputBlocked, extract_all, receipt, source_slices
from memcore.ingest.reconciler import (
    ReconcileFailClosedError,
    prepare_reconcile_writes,
    reconcile_candidates,
)
from memcore.ingest.working_verifier import consistent_outputs
from memcore.ingest.redact import filter_and_redact_turns
from memcore.ingest.slicer import (
    SessionSlice,
    Turn,
    collect_committed_spans,
)
from memcore.ingest.verifier import NLIFailClosedError, verify_candidates
from memcore.providers.reservation import PromptReservation
from memcore.model_identity import guard_ingest, ModelMismatch
from memcore.ingest.usage import _run_timestamp_for_day, _record_aborted_run
from memcore.providers.llm import (
    BudgetMeteredProvider,
    DailyBudgetExceededError,
    LLMProvider,
    check_daily_token_budget,
)
from memcore.state.entities import EntityRegistry
from memcore.state.working_sm import (
    apply_working_ops,
    archive_expired_pulses,
    format_working_archive_jsonl,
    load_working_state,
    render_working_md,
)
from memcore.ops.status import Outcome
from memcore.storage.batch import manifest
from memcore.storage.crash_protocol import FourStepCommitter, reconcile_crash_state
from memcore.storage.locks import FileSnapshotGuard
from memcore.storage.runtime_db import open_runtime_db


@dataclass
class RawSessionInput:
    source_key: str
    turns: list[Turn]
    path: str = ""
    last_mtime: float = 0.0
    last_size: int = 0
    last_line: int = 0
    default_date: str = ""


def abort_status_for_exc(exc: Exception) -> str:
    if isinstance(exc, Stage1FailClosedError):
        return Outcome.STAGE1
    if isinstance(exc, NLIFailClosedError):
        return Outcome.NLI
    if isinstance(exc, (ReconcileFailClosedError, ModelMismatch)):
        return Outcome.RECONCILE
    if isinstance(exc, InputBlocked):
        return "input_blocked"
    if isinstance(exc, DailyBudgetExceededError):
        return Outcome.BUDGET
    return f"aborted_{type(exc).__name__}"


@vault_clock
def run_ingest_batch(
    paths: VaultPaths,
    sessions: list[RawSessionInput],
    extract_provider: LLMProvider,
    nli_provider: LLMProvider | None = None,
    reconcile_provider: LLMProvider | None = None,
    registry: EntityRegistry | None = None,
    use_daemon: bool = False,
    sock_path: Path | None = None,
    daily_token_limit: int = 200_000,
    today: str | None = None,
    candidate_vectors: dict[int, list[float]] | None = None,
    fault_injector: Callable[[str], None] | None = None,
    request_limit: int = 24_000,
    git_message: str = "",
) -> dict[str, Any]:
    """Execute complete M2 ingest batch with FinOps breaker, 3-gate verification & 4-step commit."""
    day = today or now_local().date().isoformat()
    nli_llm = nli_provider or extract_provider
    rec_llm = reconcile_provider or extract_provider

    try:
        identity = guard_ingest(paths, use_daemon, sock_path)
    except ModelMismatch as exc:
        raise ReconcileFailClosedError(str(exc)) from exc
    if manifest(paths).exists():
        reconcile_crash_state(paths, use_daemon=use_daemon, sock_path=sock_path)
    # 1. FinOps daily prompt token circuit breaker (cursors untouched if exceeded)
    rt_chk = open_runtime_db(paths.runtime_db, timeout=2.0, busy_ms=1000)
    try:
        row = rt_chk.execute("SELECT value FROM meta WHERE key='recovered_inputs'").fetchone()
        recovered = set(json.loads(row[0])) if row else set()
        base_daily_tokens = check_daily_token_budget(rt_chk, limit=daily_token_limit, day_str=day)
    finally:
        rt_chk.close()

    # Snapshot before reading source spans or making slow model calls.
    working_json_path = paths.state_dir / "working.json"
    working_archive_path = paths.state_dir / "working_archive.jsonl"
    watched_files: list[Path] = [paths.working_md, working_json_path, working_archive_path, paths.profile_md]
    watched_files.extend([paths.ssot_rev_file, paths.state_dir / "rejected_proposals.json"])
    guard = FileSnapshotGuard(watched_files, observations=paths.observations_dir)

    # 2. Redact PII & strip private turns, slice losslessly, skip already-committed @L spans
    committed_spans = collect_committed_spans(paths.observations_dir)
    all_slices: list[SessionSlice] = []
    skipped_private = 0
    skipped_committed = 0
    cursor_updates: list[dict[str, Any]] = []

    receipts = []
    for sess in sessions:
        clean_turns, priv_cnt = filter_and_redact_turns(sess.turns)
        skipped_private += priv_cnt
        token = receipt(sess, clean_turns)
        if token in recovered:
            skipped_committed += 1
            continue
        receipts.append(token)
        max_line = max(int(sess.last_line), max((t.line_no for t in sess.turns), default=0))
        cursor_updates.append(
            {
                "source_key": sess.source_key,
                "path": sess.path,
                "last_mtime": sess.last_mtime,
                "last_size": sess.last_size,
                "last_line": max_line,
            }
        )
        if not clean_turns:
            continue
        uncommitted, skipped = source_slices(sess, clean_turns, day, committed_spans)
        skipped_committed += skipped
        all_slices.extend(uncommitted)

    if not all_slices:
        # Advance cursors even if all slices were already committed after a Step-1 crash recovery
        if cursor_updates:
            commit_res = FourStepCommitter(paths, use_daemon=use_daemon, sock_path=sock_path,
                              expected_identity=identity, fault_injector=fault_injector).commit(
                cursor_updates=cursor_updates, git_message=git_message, defer_push=True,
                run_record={
                    "run_at": _run_timestamp_for_day(day, today),
                    "status": "noop",
                    "summary": "all_spans_already_committed",
                },
            )
        return {
            **({"git": commit_res["git"]} if cursor_updates and "git" in commit_res else {}),
            "status": "noop",
            "slices_processed": 0,
            "skipped_private_turns": skipped_private,
            "skipped_committed_slices": skipped_committed,
            "accepted": 0,
            "rejected": 0,
        }

    working_state = load_working_state(working_json_path)

    # Shared live FinOps usage meter enforcing per-call daily_token_limit across Stage 1/2/3
    batch_usage: dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_hit_tokens": 0,
        "estimated_cost_cny": 0.0,
    }
    hold = PromptReservation(paths.runtime_db, day, daily_token_limit, fixed_day=today is not None)
    metered_extract = BudgetMeteredProvider(extract_provider, base_daily_tokens, daily_token_limit, batch_usage, hold)
    metered_nli = BudgetMeteredProvider(nli_llm, base_daily_tokens, daily_token_limit, batch_usage, hold)
    metered_rec = BudgetMeteredProvider(rec_llm, base_daily_tokens, daily_token_limit, batch_usage, hold)

    ent_ids = [e.entity_id for e in registry.entities] if registry is not None else []
    rejected_count_seen = 0

    try:
        # 4. Stage 1 Extraction
        ext_res, all_slices = extract_all(
            metered_extract,
            all_slices,
            working=compact_working_for_stage1(working_state),
            entities=ent_ids,
            limit=min(24000, request_limit),
        )

        # 5. Stage 2 Verification (3 gates, strict Fail-Closed on NLI failure)
        ver_res = verify_candidates(ext_res.candidates, all_slices, metered_nli)
        vectors = candidate_vectors or {}
        vector_map = {id(c): vectors[i] for i, c in enumerate(ver_res.accepted) if i in vectors}
        grounded, rejected_ops, proposals = consistent_outputs(
            ext_res, ver_res, working_state, all_slices, metered_nli
        )
        rejected_count_seen = len(ver_res.rejected)

        # 6. Stage 3 Four-State Reconciliation
        decisions, _rec_usage = reconcile_candidates(
            ver_res.accepted,
            paths=paths,
            judge_provider=metered_rec,
            use_daemon=use_daemon,
            sock_path=sock_path,
            expected_identity=identity,
            candidate_vectors={i: vector_map[id(c)] for i, c in enumerate(ver_res.accepted) if id(c) in vector_map},
        )
        ssot_writes, created_ids = prepare_reconcile_writes(
            decisions, paths, today=day, extra_proposals=proposals
        )

        # 7. Pure in-memory L1 working state transition + deterministic render (<=2100 chars)
        working_stats: dict[str, Any] = {"upserted": 0, "resolved": 0, "rejected_ops": [], "archived_records": []}
        if grounded or working_state.items:
            working_stats = apply_working_ops(working_state, grounded, today=day)
            expired_records = archive_expired_pulses(working_state, today=day, ttl_days=10)
            all_archived = list(working_stats.get("archived_records") or []) + expired_records
            changed_working = bool(working_stats["upserted"] or working_stats["resolved"] or all_archived)
            if changed_working or not paths.working_md.is_file():
                if all_archived and not (working_stats["upserted"] or working_stats["resolved"]):
                    working_state.updated_at = day
                if all_archived:
                    existing_arch = (
                        working_archive_path.read_text(encoding="utf-8", errors="replace")
                        if working_archive_path.is_file()
                        else ""
                    )
                    ssot_writes[working_archive_path] = format_working_archive_jsonl(existing_arch, all_archived)
                ssot_writes[working_json_path] = json.dumps(working_state.to_dict(), ensure_ascii=False, indent=2) + "\n"
                ssot_writes[paths.working_md] = render_working_md(working_state, max_chars=2100)

        working_stats["rejected_ops"].extend(rejected_ops)
        total_usage = {k: v for k, v in batch_usage.items() if k != "unsettled"}

        # 8. Lock-guarded Four-Step Commit (validates FileSnapshotGuard inside VaultWriteLock;
        #    writes hallucination_rejects atomically inside Step 3 ONLY after assert_clean passes)
        committer = FourStepCommitter(
            paths,
            use_daemon=use_daemon,
            sock_path=sock_path,
            expected_identity=identity,
            fault_injector=fault_injector,
        )
        commit_res = committer.commit(
            ssot_writes=ssot_writes, git_message=git_message, defer_push=True,
            cursor_updates=cursor_updates,
            run_record={
                "run_at": _run_timestamp_for_day(day, today),
                "turns_extracted": sum(len(sl.turns) for sl in all_slices),
                "status": "ok",
                "summary": f"accepted={len(ver_res.accepted)} created={len(created_ids)} rejected={len(ver_res.rejected)}",
                "reservation": hold.key,
                "receipts": receipts,
                "prompt_tokens": total_usage["prompt_tokens"],
                "completion_tokens": total_usage["completion_tokens"],
                "cache_hit_tokens": total_usage["cache_hit_tokens"],
                "estimated_cost_cny": total_usage["estimated_cost_cny"],
                "rejected_count": len(ver_res.rejected),
            },
            snapshot_guard=guard,
            reject_records=ver_res.rejected,
        )
    except Exception as exc:
        if manifest(paths).exists():
            pending = json.loads(manifest(paths).read_text(encoding="utf-8"))
            run = pending.get("runtime", {}).get("run") or {}
            if run.get("reservation") == hold.key:
                # Recovery owns both the spend and cursor once the manifest is durable.
                raise
        if isinstance(exc, InputBlocked) and (len(sessions) > 1 or sum(
            t.role == "user" for sess in sessions for t in sess.turns
        ) > 1):
            # The scheduler retries smaller complete turns before declaring a source blocked.
            raise
        if isinstance(exc, NLIFailClosedError):
            rejected_count_seen = max(rejected_count_seen, len(exc.rejected))
        if int(batch_usage.get("prompt_tokens", 0)) > 0 or isinstance(
            exc, (Stage1FailClosedError, NLIFailClosedError, ReconcileFailClosedError, DailyBudgetExceededError)
        ):
            from memcore.ingest.redact import redact_sensitive_text
            err_summary = (
                json.dumps(exc.detail)
                if isinstance(exc, InputBlocked)
                else f"{type(exc).__name__}: {redact_sensitive_text(str(exc))}"[:180]
            )
            _record_aborted_run(
                paths,
                usage=batch_usage,
                status=abort_status_for_exc(exc),
                summary=err_summary,
                rejected_count=rejected_count_seen,
                day=day,
                explicit_today=today,
                reservation=hold.key,
            )
        raise

    return {
        **({"git": commit_res["git"]} if "git" in commit_res else {}),
        "status": "ok",
        "slices_processed": len(all_slices),
        "skipped_private_turns": skipped_private,
        "skipped_committed_slices": skipped_committed,
        "accepted": len(ver_res.accepted),
        "rejected": len(ver_res.rejected),
        "reject_details": ver_res.rejected,
        "decisions": [(d.action, d.old_mem_id, d.reason) for d in decisions],
        "created_ids": created_ids,
        "written_paths": commit_res["written_paths"],
        "working_stats": working_stats,
        "usage": total_usage,
        "commit": commit_res,
    }
