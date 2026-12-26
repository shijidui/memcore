"""Apply the journaled runtime effects once and re-export the snapshot on recovery."""
from contextlib import closing
import json

from memcore.timeutil import vault_clock
from memcore.config import now_shanghai_str, source_type_from_key
from memcore.providers.reservation import settle
from memcore.storage.runtime_db import export_cursors_snapshot, open_runtime_db


@vault_clock
def apply_runtime(paths, effects, batch_id=None, inject=None, *, recovering=False, cursor_text=None):
    cursor_updates = effects.get("cursors")
    run_record = effects.get("run")
    reject_records = effects.get("rejects")
    cursors_written = rejects_written = exported = 0
    with closing(open_runtime_db(paths.runtime_db, timeout=5.0, busy_ms=1500)) as rt_conn:
        rt_conn.execute("BEGIN IMMEDIATE")
        # One pending manifest under the vault lock. A single high-water mark
        # suffices even if the process dies between commit and snapshot export.
        applied = rt_conn.execute("SELECT value FROM meta WHERE key='applied_batch'").fetchone()
        if not batch_id or not applied or applied[0] != batch_id:
            ts = now_shanghai_str()
            for rej in reject_records or []:
                rt_conn.execute(
                    """
                    INSERT INTO hallucination_rejects(ts, source_id, stage, verdict, reason, candidate_hash)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        str(rej["source_id"]),
                        str(rej["stage"]),
                        str(rej["verdict"]),
                        str(rej["reason"]),
                        str(rej["candidate_hash"]),
                    ),
                )
                rejects_written += 1
            for item in cursor_updates or []:
                skey = str(item["source_key"])
                stype = source_type_from_key(skey)
                rt_conn.execute(
                    """
                    INSERT INTO cursors(source_key, source_type, path, last_mtime, last_size, last_line, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        source_type=excluded.source_type,
                        path=excluded.path,
                        last_mtime=excluded.last_mtime,
                        last_size=excluded.last_size,
                        last_line=excluded.last_line,
                        updated_at=excluded.updated_at
                    WHERE excluded.last_line >= cursors.last_line
                    """,
                    (
                        skey,
                        stype,
                        str(item.get("path", "")),
                        float(item.get("last_mtime", 0.0)),
                        int(item.get("last_size", 0)),
                        int(item.get("last_line", 0)),
                        ts,
                    ),
                )
                cursors_written += 1

            if run_record:
                rt_conn.execute(
                    """
                    INSERT INTO runs(
                        run_at, agy_files, dsh_files, claude_files, gemini_files, codex_files,
                        turns_extracted, status, summary, prompt_tokens, completion_tokens,
                        cache_hit_tokens, estimated_cost_cny, rejected_count
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(run_record.get("run_at") or ts),
                        int(run_record.get("agy_files", 0)),
                        int(run_record.get("dsh_files", 0)),
                        int(run_record.get("claude_files", 0)),
                        int(run_record.get("gemini_files", 0)),
                        int(run_record.get("codex_files", 0)),
                        int(run_record.get("turns_extracted", 0)),
                        str(run_record.get("status", "ok")),
                        str(run_record.get("summary", "")),
                        int(run_record.get("prompt_tokens", 0)),
                        int(run_record.get("completion_tokens", 0)),
                        int(run_record.get("cache_hit_tokens", 0)),
                        float(run_record.get("estimated_cost_cny", 0.0)),
                        int(run_record.get("rejected_count", 0)),
                    ),
                )
                settle(rt_conn, run_record.get("reservation"), run_record.get("prompt_tokens", 0))
            if batch_id:
                rt_conn.execute("INSERT OR REPLACE INTO meta VALUES ('applied_batch', ?)", (batch_id,))
        if recovering and run_record:
            rt_conn.execute("INSERT OR REPLACE INTO meta VALUES ('recovered_inputs', ?)",
                            (json.dumps(run_record.get("receipts", [])),))
        rt_conn.commit()
        if inject:
            inject("after_step3")
        if cursor_updates:
            if inject:
                inject("before_snapshot")
            exported = export_cursors_snapshot(rt_conn, paths.cursors_snapshot, capture=cursor_text)
    return cursors_written, rejects_written, exported
