"""Targeted regression tests for the 2026-12-25 MemCore V4 full-stack audit fixes."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memcore.config import VaultPaths, connect_sqlite_ro, load_config
from memcore.doctor_codex import check_codex_hooks_trust
from memcore.ingest.extractor import MemoryCandidate, compact_working_for_stage1
from memcore.ingest.num_guard import extract_typed_numbers
from memcore.ingest.reconciler import ReconcileFailClosedError, reconcile_candidates
from memcore.ingest.requests import extract_all, plan, source_slices
from memcore.ingest.slicer import Turn
from memcore.ingest.working_verifier import hard_filter, judge
from memcore.ops import git_sync
from memcore.ops.nightly import run_nightly
from memcore.ops.status import record, sync_pending
from memcore.privacy import contains_private_turn, privacy_policy
from memcore.providers.llm import (
    BudgetMeteredProvider,
    LLMResponse,
    OpenAICompatibleProvider,
    PreRequestBlockedError,
    ScriptedLLMProvider,
)
from memcore.providers.reservation import PromptReservation
from memcore.retrieval.bm25_fallback import topic_evidence
from memcore.retrieval.pipeline import retrieve_v4
from memcore.retrieval.policy import PolicyContext
from memcore.retrieval.postprocess import _clip_fact
from memcore.retrieval.visibility import in_scope
from memcore.state.entities import EntityRegistry, EntitySpec
from memcore.state.working_sm import WorkingItem, WorkingState
from memcore.storage.runtime_db import open_runtime_db
from memcore.storage.runtime_schema import prune_old_logs


class AuditFixRegressions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)

    def test_closed_wal_readonly_fallback_and_toml(self):
        db_p = self.v.root / "wal.sqlite"
        c = sqlite3.connect(db_p)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t(x)")
        c.execute("INSERT INTO t VALUES (7)")
        c.commit()
        c.close()

        real_connect = sqlite3.connect
        calls = []

        def fake_connect(target, *args, **kwargs):
            calls.append(target)
            if isinstance(target, str) and "?mode=ro" in target:
                raise sqlite3.OperationalError("unable to open database file")
            return real_connect(target, *args, **kwargs)

        with patch("sqlite3.connect", side_effect=fake_connect):
            ro = connect_sqlite_ro(db_p)
            try:
                self.assertEqual(ro.execute("SELECT x FROM t").fetchall(), [(7,)])
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO t VALUES (8)")
            finally:
                ro.close()
        self.assertEqual(len(calls), 2)

        self.v.state_dir.mkdir(parents=True, exist_ok=True)
        self.v.config_toml.write_text(
            '[retrieval]\ntop_k = 5 # inline\nmin_vec_sim = 0.51\n[reranker]\nenabled = true\n',
            encoding="utf-8",
        )
        loaded = load_config(self.v)
        self.assertEqual(loaded["retrieval"]["top_k"], 5)
        self.assertAlmostEqual(loaded["retrieval"]["min_vec_sim"], 0.51)
        self.assertTrue(loaded["reranker"]["enabled"])

    def test_privacy_json_fullwidth_and_retrieve_v4(self):
        payload = json.dumps({"old": None, "evidence": ["[T1 | L1 | 2026-12-25 | user] #私密 秘密"]}, ensure_ascii=False)
        self.assertTrue(contains_private_turn(payload))
        self.assertFalse(contains_private_turn("历史摘要：别记这轮 功能"))
        self.assertFalse(privacy_policy("＃私密 这轮不记").remember)
        res = retrieve_v4("别记这轮，看看我的决策", profile_dir=self.v.root, use_daemon=False)
        self.assertEqual((res["mode"], res["skip_reason"], res["hits"]), ("skipped", "privacy", []))

    def test_requests_packing_compact_working_and_abbrev_span(self):
        ws = WorkingState(
            items=[
                WorkingItem(f"w-{i}", "mainlines", f"主题{i}", "进展" * 600, updated_at=f"2026-12-{10+i:02d}")
                for i in range(1, 10)
            ]
        )
        compact = compact_working_for_stage1(ws, max_bytes=4000)
        self.assertLessEqual(len(compact.encode("utf-8")), 4000)

        turns = [
            Turn(i + 1, "2026-12-25 10:00", "user" if i % 2 == 0 else "assistant", "甲" * 400 if i != 3 else "乙" * 1000)
            for i in range(30)
        ]

        class _Sess:
            source_key = "codex:bigtest"
            default_date = "2026-12-25"

        sls, skipped = source_slices(_Sess(), turns, "2026-12-25", set())
        self.assertEqual(skipped, 0)
        groups, est = plan(sls, compact, ["ent_memcore"], 24000)
        self.assertLessEqual(len(groups), 4)
        self.assertLess(est, 100000)

        # Abbreviated same-source span resolves; cross-source & out-of-range rejected
        sl = groups[0][0]
        reply = json.dumps(
            {
                "memory_candidates": [
                    {
                        "section": "sample", "source_id": "codex:bigtest@L5", "event_date": "2026-12-25",
                        "memory_type": "fact", "title": "同源简写", "fact": "内容",
                        "evidence_spans": [{"turn_idx": 0, "quote": "甲"}],
                    },
                    {
                        "section": "sample", "source_id": "codex:other@L5", "event_date": "2026-12-25",
                        "memory_type": "fact", "title": "跨源伪造", "fact": "内容",
                        "evidence_spans": [{"turn_idx": 0, "quote": "甲"}],
                    },
                    {
                        "section": "sample", "source_id": "codex:bigtest@L999", "event_date": "2026-12-25",
                        "memory_type": "fact", "title": "越界行号", "fact": "内容",
                        "evidence_spans": [{"turn_idx": 0, "quote": "甲"}],
                    },
                ],
                "working_ops": [],
            }
        )
        ext, _ = extract_all(ScriptedLLMProvider([reply]), [sl], "{}", [], limit=24000)
        self.assertEqual(ext.candidates[0].source_id, "codex:bigtest")
        self.assertEqual(ext.candidates[0].span_tag, sl.span_tag)
        self.assertEqual(ext.candidates[1].span_tag, "invalid-request-reference")
        self.assertEqual(ext.candidates[2].span_tag, "invalid-request-reference")

    def test_working_verifier_fence_scope_and_date_collision(self):
        target = WorkingItem("w1", "mainlines", "记忆库工程化", "旧摘要", entity_ids=[])
        date_item = WorkingItem("w2", "commitments", "2026-12-22", "放假")
        op = {"op": "upsert", "item_id": "w1", "section": "mainlines", "topic": "记忆库工程化",
              "summary": "新进展", "entity_ids": ["ent_memcore"]}
        self.assertEqual(hard_filter(op, target, [target, date_item], "2026-12-22 决定继续改 MemCore"), "")
        target_scoped = WorkingItem("w1", "mainlines", "记忆库工程化", "旧摘要", entity_ids=["ent_a"])
        self.assertEqual(hard_filter(op, target_scoped, [target_scoped], "记忆库工程化"), "scope_change")
        fenced = ScriptedLLMProvider(['```json\n{"verdict":"SUPPORTED"}\n```'])
        self.assertEqual(judge(fenced, target, op, ["[T0 | L1 | 2026-12-25 | user] 记忆库工程化"], []), "SUPPORTED")

    def test_reconciler_noop_invalid_id_and_reservation_cleanup(self):
        self.v.observations_dir.mkdir(parents=True, exist_ok=True)
        (self.v.observations_dir / "2026-12-25.md").write_text(
            "## 今日样本\n1. **决策。** 启用缓存。 <!-- mem:id=20261225-aa1122 type=project_decision -->\n",
            encoding="utf-8",
        )
        cand = MemoryCandidate("sample", "agy:x", "agy:x@L1-L1", "2026-12-25", "project_decision", "决策", "关闭缓存")
        bad_judge = ScriptedLLMProvider(['{"action":"NOOP","old_mem_id":"bogus-id","reason":"dup"}'] * 2)
        with self.assertRaises(ReconcileFailClosedError):
            reconcile_candidates([cand], self.v, bad_judge, use_daemon=False)

        hold = PromptReservation(self.v.runtime_db, "2026-12-25", 50000, fixed_day=True)
        metered = BudgetMeteredProvider(
            OpenAICompatibleProvider("https://custom.invalid", "test", api_key=""), 0, 50000, reservation=hold
        )
        with self.assertRaises(PreRequestBlockedError):
            metered.complete([{"role": "user", "content": "hello"}])
        rt = open_runtime_db(self.v.runtime_db)
        try:
            rt.execute("INSERT INTO meta VALUES ('prompt_hold:2020-01-01:stale', '9999')")
            rt.commit()
            prune_old_logs(rt)
            holds = rt.execute("SELECT key, value FROM meta WHERE key LIKE 'prompt_hold:%'").fetchall()
            self.assertEqual(holds, [])
        finally:
            rt.close()

    def test_doctor_codex_tristate_and_sync_pending_clear(self):
        cdir = self.v.root / "codex"
        cdir.mkdir()
        hooks = cdir / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"command": "python3 agent_hook.py"}]}]}}))
        cfg = cdir / "config.toml"
        hook_key = json.dumps(f"{hooks}:session_start:0:0")
        cfg.write_text(
            f'[features]\nmemories = true\n[memories]\nuse_memories = false\ngenerate_memories = false\n'
            f'[hooks.state.{hook_key}]\nenabled = true\n'
        )
        self.assertEqual(check_codex_hooks_trust(cdir)[0], "PASS")
        cfg.write_text(
            f'[features]\nmemories = true\n[hooks.state.{hook_key}]\nenabled = true\n'
        )
        self.assertEqual(check_codex_hooks_trust(cdir)[0], "WARN")

        # sync_pending clears when upstream already matches HEAD even with untracked file
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.v.root), *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        (self.v.root / ".gitignore").write_text(".index/\ncodex/\n")
        git("add", ".gitignore")
        git("commit", "-qm", "init")
        git("remote", "add", "origin", str(self.v.root / "absent.git"))
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("branch", "--set-upstream-to=origin/main", "main")
        (self.v.root / "notes.txt").write_text("unmanaged")
        record(self.v, "ok", sync={"ok": False})
        self.assertTrue(sync_pending(self.v))
        res = run_nightly(self.v.root, sources="", use_daemon=False)
        self.assertTrue(res["ok"], res)
        self.assertFalse(sync_pending(self.v))

    def test_entity_subdir_scope_clip_bm25_and_num_guard(self):
        reg = EntityRegistry([
            EntitySpec("ent_orbitkit", "OrbitKit", ("orbitkit",), (), ("*/orbitkit",)),
            EntitySpec("ent_memcore", "MemCore", ("MemCore",), (), ("*/profile",)),
        ])
        self.assertEqual(reg.match_workspace(["/tmp/work/profile/src/memcore"]), ["ent_memcore"])
        self.assertEqual(reg.match_workspace(["/tmp/work/orbitkit-matrix/src"]), [])

        pctx = PolicyContext(True, False, (), ("ent_memcore",), (), ("ent_memcore",))
        cands = [{"mem_id": "b1", "memory_type": "project_decision", "entity_ids": ["ent_orbitkit"]}]
        self.assertEqual(len(in_scope(cands, pctx)), 1)

        text = "A" * 21 + "未" + "B" * 39
        clipped = _clip_fact(text, 60)
        self.assertLessEqual(len(clipped), 60)
        self.assertLessEqual(clipped.count("A"), 21)
        self.assertLessEqual(clipped.count("B"), 39)

        p_exp = PolicyContext(True, False, ("ent_memcore",), (), (), ("ent_memcore",))
        terms, overview = topic_evidence("MemCore 之前定了什么？", p_exp, reg)
        self.assertTrue(overview)
        self.assertNotIn("前定", terms)

        self.assertIn(("unit:byte", "45056"), extract_typed_numbers("限制 45056 bytes", include_plain=False))
        self.assertIn(("pct", "100"), extract_typed_numbers("命中率百分之百", include_plain=False))
        self.assertIn(("pct", "10"), extract_typed_numbers("提升百分之十", include_plain=False))

        # Antigravity PreInvocation with empty lastUserInput (system wakeup) must not log MissingField
        from memcore.hooks.cli import handle_hook_event
        self.v.index_dir.mkdir(parents=True, exist_ok=True)
        out = handle_hook_event(
            "antigravity", "PreInvocation",
            json.dumps({"invocationNum": 0, "conversationId": "c1", "lastUserInput": ""}),
            vault_dir=self.v.root, use_daemon=False,
        )
        self.assertEqual(out, {"injectSteps": [], "terminationBehavior": ""})
        if self.v.runtime_db.is_file():
            rt = open_runtime_db(self.v.runtime_db)
            try:
                self.assertEqual(rt.execute("SELECT count(*) FROM hook_errors").fetchone()[0], 0)
            finally:
                rt.close()
