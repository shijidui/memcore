import json
import sqlite3
import tempfile
import unittest
from contextlib import closing

from memcore.config import VaultPaths
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn
from memcore.ingest.verifier import NLIFailClosedError
from memcore.providers.llm import (BudgetMeteredProvider, DailyBudgetExceededError, LLMResponse,
                                   ScriptedLLMProvider, estimate_prompt_tokens)
from memcore.providers.reservation import PromptReservation
from memcore.state.context_renderer import build_context_text
from memcore.state.working_sm import WorkingItem, WorkingState, save_working_state
from memcore.storage.locks import FileDriftError

DAY = "2026-12-22"
YES = '{"verdict":"SUPPORTED"}'


def evidence(text):
    return dict(source_id="agy:test", evidence_spans=[dict(turn_idx=0, quote=text)])


def resolve(text, item="a", note="已完成"):
    return dict(op="resolve", item_id=item, resolution_note=note, **evidence(text))


class WaveIngest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.w = self.v.state_dir / "working.json"
        self.archive = self.w.with_name("working_archive.jsonl")
        self.v.profile_md.write_text("保密占位")
        self.seed("发布任务", "测试任务")

    def seed(self, a, b):
        save_working_state(self.w, WorkingState(items=[
            WorkingItem("a", "mainlines", a, "等待发布"),
            WorkingItem("b", "mainlines", b, "等待测试"),
        ]))

    def rows(self, sql):
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            return db.execute(sql).fetchall()

    def ingest(self, text, ops, role="user", judge=None, facts=(), props=(), model=None, limit=200000):
        session = RawSessionInput("agy:test", [Turn(1, DAY, role, text)])
        data = dict(memory_candidates=facts, working_ops=ops, profile_proposals=props)
        model = model or ScriptedLLMProvider([json.dumps(data)])
        self.judge = judge or ScriptedLLMProvider([YES])
        return run_ingest_batch(self.v, [session], model, nli_provider=self.judge,
                                today=DAY, daily_token_limit=limit)

    def test_reject_wrong_direction_role_target_and_pin(self):
        for text, role, item in [
            ("今天只想讨论配色方案，发布任务还没有完成", "user", "a"),
            ("发布任务完成了吗？", "user", "a"), ("如果发布任务完成了就休息", "user", "a"),
            ("发布任务已完成", "assistant", "a"), ("发布任务已完成", "user", "b"),
            ("发布任务已完成", "user", "missing"), ("取消了", "user", "a")
        ]:
            self.ingest(text, [resolve(text, item)], role)
            self.assertFalse(self.judge.calls)
        text = "讨论配色"
        op = dict(op="upsert", section="mainlines", topic="发布任务", summary="发布已完成", pinned=True)
        self.ingest(text, [dict(op, source_id="agy:test"), dict(op, **evidence(text))])
        for verdict in ("INSUFFICIENT", "CONTRADICTED"):
            self.ingest(text, [dict(op, item_id="a", **evidence(text))],
                        judge=ScriptedLLMProvider([json.dumps(dict(verdict=verdict))]))
            self.assertNotIn("保密占位", str(self.judge.calls))
        self.assertEqual(len(self.rows("select stage,reason from hallucination_rejects where source_id='agy:test'")), 11)
        self.assertEqual(self.rows("select last_line from cursors"), [(1,)])
        self.assertFalse(self.archive.exists())
        first = json.loads(self.w.read_text())["items"][0]
        self.assertFalse(first["pinned"])
        self.assertEqual(first["status"], "active")
        for body in (self.v.working_md.read_text(), build_context_text(self.v.root)):
            self.assertIn("等待发布", body)
            self.assertNotIn("发布已完成", body)

    def test_cancel_replay(self):
        text = "不做了，取消发布"
        for _ in range(2):
            self.ingest(text, [resolve(text, note="取消发布")])
            self.assertEqual(len(self.archive.read_text().splitlines()), 1)
            self.assertIn("取消发布", self.archive.read_text())
            self.assertNotIn("等待发布", build_context_text(self.v.root))

    def test_two_targets(self):
        self.seed("A", "B")
        text = "A 已完成，B 还没做"
        self.ingest(text, [resolve(text), resolve(text, "b")])
        self.assertEqual([i["item_id"] for i in json.loads(self.w.read_text())["items"]], ["b"])
        self.assertIn("等待发布", self.archive.read_text())
        self.assertNotIn("等待测试", self.archive.read_text())
        self.assertIn("等待测试", self.v.working_md.read_text())

    def test_dispute_isolated_from_independent_fact(self):
        text = "发布任务未完成，配色采用蓝色"
        facts = [dict(section="sample", event_date=DAY, memory_type="fact", title=t, fact=f, **evidence(text))
                 for t, f in [("发布任务", "发布任务已完成"), ("配色", "配色采用蓝色")]]
        prop = dict(content="发布任务已完成", evidence=text, rationale="更新", risk="低")
        self.ingest(text, [resolve(text)], facts=facts, props=[prop],
                    judge=ScriptedLLMProvider(['{"verdict":"ENTAILED"}'] * 2))
        obs = "".join(p.read_text() for p in self.v.observations_dir.glob("*.md"))
        self.assertIn("配色采用蓝色", obs)
        self.assertNotIn("发布任务已完成", obs + self.v.profile_md.read_text() + build_context_text(self.v.root))
        self.assertEqual(self.rows("select count(*) from hallucination_rejects where stage='consistency'"), [(2,)])

    def test_judge_failures_and_drift(self):
        text = "发布任务已完成"
        for response in (TimeoutError(), "{}"):
            with self.assertRaises(NLIFailClosedError):
                self.ingest(text, [resolve(text)], judge=ScriptedLLMProvider([response] * 2))

        def drift(_):
            self.v.working_md.write_text("手工修改")
            return YES

        with self.assertRaises(FileDriftError):
            self.ingest(text, [resolve(text)], judge=ScriptedLLMProvider(handler=drift))
        self.assertEqual(self.v.working_md.read_text(), "手工修改")
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.rows("select * from cursors"), [])
        self.assertEqual(self.rows("select prompt_tokens from runs order by id"), [(120,), (360,), (240,)])

    def test_retry_reservation_and_unknown_usage(self):
        model = ScriptedLLMProvider([LLMResponse("{}", prompt_tokens=1800)])
        with self.assertRaises(DailyBudgetExceededError):
            self.ingest("测试", [], model=model, limit=2200)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(self.rows("select prompt_tokens from runs"), [(1800,)])
        self.assertEqual(self.rows("select * from cursors"), [])
        msg = [dict(role="user", content="测试")]
        size = estimate_prompt_tokens(msg)
        inner = ScriptedLLMProvider([LLMResponse("ok")])
        with self.assertRaises(DailyBudgetExceededError):
            BudgetMeteredProvider(inner, 1, size).complete(msg)
        self.assertFalse(inner.calls)
        self.assertEqual(BudgetMeteredProvider(inner, 0, size).complete(msg).prompt_tokens, size)
        first = PromptReservation(self.v.runtime_db, DAY, 1800 + size, fixed_day=True)
        second = PromptReservation(self.v.runtime_db, DAY, 1800 + size, fixed_day=True)
        first.adjust(size, admission=True)
        with self.assertRaises(DailyBudgetExceededError):
            second.adjust(size, admission=True)
