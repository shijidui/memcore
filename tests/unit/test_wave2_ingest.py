import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from test_layout import compress_zstd

from memcore.config import VaultPaths
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn, collect_committed_spans, slice_session_turns, filter_uncommitted_slices
from memcore.ops.nightly import run_nightly
from memcore.providers.llm import ScriptedLLMProvider, estimate_prompt_tokens
from memcore.state.working_sm import WorkingItem, WorkingState, save_working_state
from memcore.storage.batch import manifest
from memcore.storage.crash_protocol import FourStepCommitter, reconcile_crash_state
from test_wave2_short import nightly, row

DAY = "2026-12-22"
STAMP = DAY + "T01:00:00Z"
CLIENTS = ("codex", "claude", "agy", "dsh", "gemini")
EMPTY = '{"memory_candidates":[],"working_ops":[]}'


def write_client(root, client, pairs):
    path = root / "--wave" / "test" / "session.v4.jsonl.zstd"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for user, assistant in pairs:
        if client == "gemini":
            rows.append(dict(time=STAMP, title="Prompted " + user, safeHtmlItem=[dict(html=assistant)]))
            continue
        for role, text in [("user", user), ("assistant", assistant)]:
            if not text:
                continue
            if client == "codex":
                rec = json.loads(row(text, role))
            elif client == "claude":
                rec = dict(type=role, timestamp=STAMP, message=dict(content=text))
            elif client == "agy":
                rec = dict(type="USER_INPUT" if role == "user" else "PLANNER_RESPONSE",
                           source="USER_EXPLICIT" if role == "user" else "MODEL", content=text, created_at=STAMP)
            else:
                data = dict(source=dict(kind="user"), content=text) if role == "user" else dict(message=dict(content=text))
                rec = dict(type=role + "/message", time=1797901200000, data=data)
            rows.append(rec)
    raw = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode()
    if client == "gemini":
        path = root / "MyActivity.json"
        path.write_text(json.dumps(rows))
    else:
        if client == "dsh":
            packed = compress_zstd(raw)
            if packed is None:
                raise unittest.SkipTest("zstd unavailable on Python <3.14 without zstd CLI")
            path.write_bytes(packed)
        else:
            path.write_bytes(raw)
    overrides = {client + "_glob": str(path), "dsh_sessions_dir": root, "imports_path": root / "absent"}
    return dict(sources=client, gemini_path=str(path), since_days=0, source_overrides=overrides)


def seed(v):
    save_working_state(v.state_dir / "working.json", WorkingState(items=[
        WorkingItem("a", "mainlines", "发布任务", "等待发布")]))


def rows(db_path, sql):
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute(sql).fetchall()


def response(messages):
    system, body = (m["content"] for m in messages)
    if "独立核验状态" in system:
        return '{"verdict":"SUPPORTED"}'
    if "NLI" in system:
        return '{"verdict":"ENTAILED"}'
    if "冲突裁决器" in system:
        mid = re.search(r"mem_id=([\w-]+)", body)[1]
        return json.dumps(dict(old_mem_id=mid, action="SUPERSEDE", reason="尾段取消"))
    source = re.search(r"=== SESSION (\S+)", body)[1]
    facts, ops = [], []
    for title, quote in [("发版策略", "决定发布"), ("配色方案", "配色采用蓝色"), ("发版策略", "最终取消发布")]:
        if quote in body:
            evidence = dict(source_id=source, evidence_spans=[dict(turn_idx=0, quote=quote)])
            facts.append(dict(section="sample", event_date=DAY, memory_type="project_decision",
                              title=title, fact=quote, **evidence))
            if quote == "最终取消发布":
                ops.append(dict(op="resolve", item_id="a", resolution_note="取消发布", **evidence))
    return json.dumps(dict(memory_candidates=facts, working_ops=ops))


class LongInputs(unittest.TestCase):
    def test_five_clients_privacy_fragment_restart(self):
        code = "\n```py\n" + "HIDDEN_CODE\n" * 10 + "```\n"
        long = "决定发布。" + "甲" * 12300 + "配色采用蓝色。" + "乙" * 12500 + code + "最终取消发布"
        for client in CLIENTS:
            with self.subTest(client=client), tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                seed(v)
                pairs = [("#私密 HIDDEN_INPUT", "")]
                def run(model):
                    return run_nightly(tmp, no_commit=True, use_daemon=False, provider=model,
                                       **write_client(v.root, client, pairs))
                self.assertTrue(run(ScriptedLLMProvider())["ok"])
                pairs[0] = (pairs[0][0], "HIDDEN_ANSWER")
                pairs.append((long, "丙" * 702 + "回复尾部"))
                fail = ScriptedLLMProvider([EMPTY, "bad", "bad"])
                self.assertEqual(run(fail)["status"], "stage1_fail_closed")
                self.assertEqual(rows(v.runtime_db, "select last_line from cursors"), [(1,)])
                self.assertFalse(list(v.observations_dir.glob("*.md")))
                self.assertFalse((v.state_dir / "working_archive.jsonl").exists())
                llm = ScriptedLLMProvider(handler=response)
                result = run(llm)
                self.assertTrue(result["ok"], result)
                calls = [m for m in llm.calls if "=== SESSION " in m[1]["content"]]
                self.assertTrue(all(estimate_prompt_tokens(m) <= 24000 for m in calls))
                tags = [re.search(r"=== SESSION \S+ \(([^)]+)\)", m[1]["content"])[1] for m in calls]
                self.assertEqual(len(tags), len(set(tags)))
                self.assertGreater(len(tags), 4)
                self.assertEqual(fail.calls[:2], calls[:2])
                self.assertIn("回复尾部", str(calls))
                self.assertIn("[已省略代码块]", str(calls))
                self.assertNotIn("HIDDEN", str(llm.calls + fail.calls))
                self.assertEqual(rows(v.runtime_db, "select last_line from cursors"), [(2 if client == "gemini" else 4,)])
                self.assertEqual(rows(v.index_db, "select fact from chunks where status='active' order by fact"),
                                 [("最终取消发布",), ("配色采用蓝色",)])
                self.assertEqual(rows(v.index_db, "select fact from chunks where status='superseded'"), [("决定发布",)])
                doc = (v.observations_dir / (DAY + ".md")).read_text()
                self.assertEqual(doc.count("~v1."), 3)
                self.assertNotIn("HIDDEN", doc + str(rows(v.runtime_db, "select * from runs")))
                self.assertEqual(rows(v.runtime_db, "select * from hook_dedup"), [])
                self.assertEqual(json.loads((v.state_dir / "working.json").read_text())["items"], [])
                self.assertNotIn("等待发布", v.working_md.read_text())
                self.assertTrue(run(ScriptedLLMProvider())["ok"])
                self.assertEqual(len((v.state_dir / "working_archive.jsonl").read_text().splitlines()), 1)

    def test_boundaries_and_same_time(self):
        pairs = [("甲" * (n - 1) + "尾", "乙" * (m - 1) + "末") for n, m in
                 [(899, 699), (900, 700), (901, 701), (23999, 699), (24000, 700), (24001, 701)]]
        for client in CLIENTS:
            with self.subTest(client=client), tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                model = ScriptedLLMProvider(handler=lambda _: EMPTY)
                options = write_client(v.root, client, pairs)
                r = run_nightly(tmp, no_commit=True, use_daemon=False, provider=model,
                                max_batches=0, daily_token_limit=600000, **options)
                self.assertTrue(r["ok"], r)
                body = "".join(m[1]["content"] for m in model.calls)
                self.assertEqual(body.count("甲"), sum(x.count("甲") for x, _ in pairs))
                self.assertEqual(body.count("乙"), sum(y.count("乙") for _, y in pairs))
                self.assertEqual(body.count("尾"), 6)
                self.assertEqual(body.count("末"), 6)
                self.assertTrue(all(estimate_prompt_tokens(m) <= 24000 for m in model.calls))
                self.assertEqual(rows(v.runtime_db, "select last_line from cursors"), [(6 if client == "gemini" else 12,)])

    def test_legacy_line_does_not_complete_fragments(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "old.md").write_text("<!-- mem:id=old src=agy:x@L1-L1 -->")
            slices = slice_session_turns("agy:x", [Turn(1, DAY, "user", "长" * 25000)])
            committed = collect_committed_spans(p)
            self.assertEqual(filter_uncommitted_slices(slices, committed), slices)
            parts = slices[0].fragments
            self.assertEqual(filter_uncommitted_slices(parts, committed), list(parts))
            self.assertEqual("".join(sl.turns[0].text for sl in parts), "长" * 25000)

    def test_blocked_source_does_not_starve_independent_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            v = VaultPaths.from_dir(tmp)
            (v.root / "small.jsonl").write_text(row("取消发布"))
            (v.root / "big.jsonl").write_text(row("巨" * 30000) + row("不能越过前缀"))
            model = ScriptedLLMProvider([EMPTY])
            result = nightly(v, v.root / "*.jsonl", model, daily_token_limit=5000, max_batches=1)
            self.assertIn("codex:big", result["blocked"])
            self.assertEqual(len(model.calls), 1)
            self.assertNotIn("巨", str(model.calls))
            self.assertEqual(rows(v.runtime_db, "select source_key,last_line from cursors"), [("codex:small", 1)])
            info, cost = rows(v.runtime_db, "select summary,prompt_tokens from runs where status='input_blocked'")[0]
            self.assertEqual(json.loads(info)["line"], 1)
            self.assertEqual(cost, 0)
            FourStepCommitter(v, False).commit(cursor_updates=[dict(source_key="codex:small", last_line=0)])
            self.assertEqual(rows(v.runtime_db, "select last_line from cursors"), [(1,)])

    def test_recovery_matrix(self):
        def execute(kind, point):
            with tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                if kind in ("working", "mixed"):
                    seed(v)
                session = RawSessionInput("agy:retry", [Turn(1, DAY, "user", "最终取消发布")])
                ev = dict(source_id=session.source_key, evidence_spans=[dict(turn_idx=0, quote="最终取消发布")])
                ops = [dict(op="resolve", item_id="a", resolution_note="取消发布", **ev)]
                props = [dict(content="改用文档", evidence="试验", rationale="偏好", risk="待确认")]
                facts = [dict(section="sample", title="发布任务", fact="最终取消发布", event_date=DAY,
                              memory_type="project_decision", **ev)]
                data = dict(memory_candidates=facts if kind == "mixed" else [],
                            working_ops=ops if kind in ("working", "mixed") else [],
                            profile_proposals=props if kind in ("proposal", "mixed") else [])
                provider = ScriptedLLMProvider([json.dumps(data), '{"verdict":"ENTAILED"}', '{"verdict":"SUPPORTED"}'])

                def fail(step):
                    if step == point:
                        raise RuntimeError("interrupted")

                if point:
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        run_ingest_batch(v, [session], provider, today=DAY, fault_injector=fail)
                    self.assertTrue(manifest(v).is_file())
                    self.assertTrue(reconcile_crash_state(v, False)["reconciled"])
                    self.assertFalse(reconcile_crash_state(v, False)["reconciled"])
                    retry = ScriptedLLMProvider()
                    self.assertEqual(run_ingest_batch(v, [session], retry, today=DAY)["status"], "noop")
                    self.assertFalse(retry.calls)
                else:
                    run_ingest_batch(v, [session], provider, today=DAY)
                self.assertFalse(manifest(v).exists())
                cursor = rows(v.runtime_db, "select source_key,last_line from cursors")
                self.assertEqual(cursor, [("agy:retry", 1)])
                self.assertEqual(json.loads(v.cursors_snapshot.read_text())["cursors"]["agy:retry"][2], 1)
                runs = rows(v.runtime_db, "select status,prompt_tokens from runs")
                self.assertEqual(runs, [("ok", len(provider.calls)*120)])
                self.assertFalse(rows(v.runtime_db, "select * from meta where key like 'prompt_hold:%'"))
                files = [v.profile_md, v.working_md, v.state_dir / "working.json",
                         v.state_dir / "working_archive.jsonl", v.observations_dir / (DAY + ".md")]
                texts = [p.read_text() if p.exists() else "" for p in files]
                self.assertEqual(texts[0].count("改用文档"), int(kind in ("proposal", "mixed")))
                self.assertEqual(len(texts[3].splitlines()), int(kind in ("working", "mixed")))
                self.assertEqual(texts[4].count("<!-- mem:"), int(kind == "mixed"))
                return texts, cursor, runs, rows(v.index_db, "select mem_id,status from chunks")

        for kind in ("working", "proposal", "cursor", "mixed"):
            reference = execute(kind, None)
            for point in ("after_step1", "after_step2", "after_step3", "before_snapshot"):
                with self.subTest(kind=kind, point=point):
                    self.assertEqual(execute(kind, point), reference)

    def test_remaining_budget_defers_before_first_piece(self):
        with tempfile.TemporaryDirectory() as tmp:
            v = VaultPaths.from_dir(tmp)
            path = v.root / "trial.jsonl"
            path.write_text(row("短输入"))
            self.assertTrue(nightly(v, path, ScriptedLLMProvider([EMPTY]))["ok"])
            with closing(sqlite3.connect(v.runtime_db)) as db, db:
                db.execute("update runs set prompt_tokens=15000 where prompt_tokens>0")
            with path.open("a") as f:
                f.write(row("长" * 7000))
            model = ScriptedLLMProvider()
            result = nightly(v, path, model, daily_token_limit=30000)
            self.assertEqual(result["status"], "daily_budget_exceeded")
            self.assertFalse(model.calls)
            self.assertEqual(rows(v.runtime_db, "select last_line from cursors"), [(1,)])
