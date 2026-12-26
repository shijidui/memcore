"""End-to-end synthetic cases. Set MEMCORE_TEST_MODEL_DIR for the local BGE run."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from memcore.platform.ipc import temp_ipc_dir
import time
import unittest
from contextlib import closing

from test_layout import PYTHON_ENV, PACKAGE_PARENT
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.hooks.cli import handle_hook_event
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.slicer import Turn
from memcore.ops.forget_undo import forget_memory, undo_transaction
from memcore.providers.llm import ScriptedLLMProvider
from memcore.retrieval.client import health_via_daemon
from memcore.retrieval.pipeline import retrieve_v4
from memcore.state.working_sm import WorkingItem, WorkingState, save_working_state
from memcore.storage.index_db import sync_index_db
from test_wave_reconcile import adjudicate, day
from test_wave_retrieval import BENCH, UNKNOWN
from test_wave2_fts import QUERY, WORKSPACE, fixture

MODEL = os.environ.get("MEMCORE_TEST_MODEL_DIR")



class FullText(unittest.TestCase):
    hybrid = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=temp_ipc_dir())
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.seq = 0

    def start(self):
        self.v.state_dir.mkdir(exist_ok=True)
        reg = self.v.state_dir / "entities.json"
        if not reg.exists():
            reg.write_text('{"entities":[]}')
        if self.hybrid:
            proc = subprocess.Popen([sys.executable, "-B", "-m", "memcore.cli", "daemon",
                                     "--vault", str(self.v.root), "--model-dir", MODEL,
                                     "--sock", str(self.v.sock_path)],
                                    env={**os.environ, "PYTHONPATH": PACKAGE_PARENT})
            self.addCleanup(proc.wait, 5)
            self.addCleanup(proc.terminate)
            for _ in range(150):
                self.assertIsNone(proc.poll())
                health = health_via_daemon(self.v.sock_path, timeout=.2)
                if health and health.get("ok"):
                    self.assertEqual(health["dim"], 512)
                    break
                time.sleep(.1)
            else:
                self.fail("isolated BGE not ready")
        info = sync_index_db(self.v, use_daemon=self.hybrid)
        if self.hybrid:
            self.assertEqual(info["embedded"], info["active_chunks"])

    def ask(self, query, ids, cwd="", short=False):
        self.seq += 1
        mode = "policy_short_circuit" if short else ("hybrid_v4" if self.hybrid else "bm25_fallback")
        result = retrieve_v4(query, self.v.root, [cwd] if cwd else [], use_daemon=self.hybrid, env={})
        self.assertEqual(result["mode"], mode)
        retrieved = [h["mem_id"] for h in result["hits"]]
        payload = json.dumps(dict(prompt=query, session_id=f"new-{self.seq}", cwd=cwd))
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            out = handle_hook_event("codex", "UserPromptSubmit", payload, self.v.root,
                                    use_daemon=self.hybrid, env={})
            self.assertLessEqual(connect.call_count, 2)
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            row = db.execute("SELECT mode,hit_ids FROM recall_logs ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(retrieved, ids, f"retrieval; Hook mode/IDs={row}, nonempty={bool(out)}")
        self.assertEqual(row, (mode, ",".join(ids)), "shown IDs")
        if not ids:
            self.assertEqual(out, {})
            return ""
        return out["hookSpecificOutput"]["additionalContext"]

    def test_replace_across_clients(self):
        self.start()
        w = self.v.state_dir / "working.json"
        save_working_state(w, WorkingState(items=[WorkingItem("release", "mainlines", "版本发布", "立即发布")]))
        for i, text in enumerate(("版本发布决定为立即发布", "版本发布决定为暂停发布")):
            key = f"agy:release{i}"
            ev = dict(source_id=key, evidence_spans=[dict(turn_idx=0, quote=text)])
            fact = dict(section="sample", title="版本发布决定", fact=text, event_date=day(1-i),
                        memory_type="project_decision", **ev)
            op = dict(op="upsert", item_id="release", section="mainlines", topic="版本发布",
                      summary=text, **ev)
            data = dict(memory_candidates=[fact], working_ops=[op] if i else [])
            result = run_ingest_batch(
                self.v, [RawSessionInput(key, [Turn(1, day(1-i), "user", text)])],
                ScriptedLLMProvider([json.dumps(data)]),
                ScriptedLLMProvider(['{"verdict":"ENTAILED"}', '{"verdict":"SUPPORTED"}']),
                ScriptedLLMProvider(handler=adjudicate), today=day(1-i), use_daemon=self.hybrid)
            self.assertEqual([d[0] for d in result["decisions"]], ["SUPERSEDE" if i else "ADD"])
        with closing(sqlite3.connect(self.v.index_db)) as db:
            current, = db.execute("SELECT mem_id FROM chunks WHERE status='active'").fetchall()
            old, = db.execute("SELECT mem_id FROM chunks WHERE superseded_by=?", current).fetchall()
            self.assertNotEqual(old, current)
            self.assertEqual(db.execute("SELECT mem_id FROM chunks_fts").fetchall(), [current])
        self.assertEqual(json.loads(w.read_text())["items"][0]["summary"], text)
        boot = handle_hook_event("codex", "SessionStart", '{"session_id":"new-1"}', self.v.root, env={})
        question = "我之前的版本发布决定是什么"
        bodies = [boot["hookSpecificOutput"]["additionalContext"], self.ask(question, [current[0]])]
        for event in ("SessionStart", "UserPromptSubmit"):
            proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", "hook", "--vault", str(self.v.root),
                                   "--client", "codex", "--event", event],
                                  input=json.dumps(dict(session_id="cli", prompt=question)),
                                  capture_output=True, text=True, check=True, timeout=10,
                                  env={**PYTHON_ENV, "PATH": os.environ["PATH"], "HOME": str(self.v.root),
                                       "USERPROFILE": str(self.v.root)}, encoding="utf-8")
            bodies.append(json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"])
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            mode = db.execute("SELECT mode FROM recall_logs ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertEqual(mode, "hybrid_v4" if self.hybrid else "bm25_fallback")
        for body in bodies:
            self.assertIn("暂停发布", body)
            self.assertNotIn("立即发布", body)
            self.assertNotIn(old[0], body)

    def test_retract_undo(self):
        self.v.observations_dir.mkdir()
        (self.v.observations_dir / (day()+".md")).write_text(
            "## 今日样本\n1. **报告保存格式。** 默认报告保存格式为 PDF。 <!-- mem:id=only type=hard_constraint -->\n")
        self.start()
        q = "我之前规定的报告保存格式是什么"
        self.assertIn("PDF", self.ask(q, ["only"]))
        tx = forget_memory(self.v, "only", use_daemon=self.hybrid)
        self.ask(q, [])
        undo_transaction(self.v, tx["tx_id"], use_daemon=self.hybrid)
        self.assertIn("PDF", self.ask(q, ["only"]))

    def test_clip(self):
        self.v.observations_dir.mkdir()
        path = self.v.observations_dir / (day()+".md")
        self.start()
        values = ("尚未完成，限额 10 MB，2026-12-25 生效", "已经完成，限额 10 GB，2026-12-26 生效")
        for i, value in enumerate(values):
            with self.subTest(value=value):
                path.write_text(f"## 今日样本\n1. **归档进度。** 归档进度与限额说明{'例'*112}{value}{'尾'*180} "
                                f"<!-- mem:id=clip{i} type=hard_constraint -->\n")
                sync_index_db(self.v, use_daemon=self.hybrid)
                body = self.ask("我之前规定的归档进度与限额说明是什么", [f"clip{i}"])
                self.assertIn("…", body)
                self.assertIn(value, body)
                for wrong in values[1-i].split("，"):
                    self.assertNotIn(wrong, body)

    def test_scope(self):
        self.check_scope(noise=True)

    def test_scope_clean(self):
        self.check_scope(noise=False)

    def check_scope(self, noise):
        fixture(self.v)
        path = next(self.v.observations_dir.glob("*.md"))
        if not noise:
            lines = path.read_text().splitlines()
            path.write_text("\n".join(line for line in lines if "id=other" not in line) + "\n")
        reg = self.v.state_dir / "entities.json"
        data = json.loads(reg.read_text())
        data["entities"].append(dict(entity_id="ent_gamma", aliases=["GammaVault"], workspace_globs=["/work/gamma"]))
        reg.write_text(json.dumps(data))
        with path.open("a") as f:
            f.write(f"32. **{QUERY}。** 必须先写双份快照。 <!-- mem:id=gamma type=project_decision ent=ent_gamma -->\n"
                    f"33. **{QUERY}。** 私人作息记录。 <!-- mem:id=private type=fact -->\n")
        self.start()
        self.ask(QUERY, [], short=True)
        for cwd, mid, good, bad in [(WORKSPACE[0], "correct", "WAL", "双份快照"),
                                    ("/work/gamma", "gamma", "双份快照", "WAL")]:
            with self.subTest(cwd=cwd):
                body = self.ask(QUERY, [mid], cwd)
                self.assertIn(good, body)
                self.assertNotIn(bad, body)
                self.assertNotIn("私人作息", body)

    def test_unknown(self):
        shutil.copytree(BENCH / "demo_vault", self.v.root, dirs_exist_ok=True)
        self.start()
        for q in UNKNOWN:
            self.ask(q, [])
        if self.hybrid:
            with closing(sqlite3.connect(self.v.index_db)) as db:
                db.execute("UPDATE chunks SET vec=NULL,dim=0 WHERE rowid%2=0")
                db.commit()
                n, total = db.execute("SELECT count(vec),count(*) FROM chunks WHERE status='active'").fetchone()
                self.assertTrue(0 < n < total)
            sync_index_db(self.v, use_daemon=False, force_rev_bump=True)
            self.assertEqual(health_via_daemon(self.v.sock_path, timeout=1)["cached_chunks"], n)
            for q in UNKNOWN:
                self.ask(q, [])


@unittest.skipUnless(MODEL, "set MEMCORE_TEST_MODEL_DIR to exercise BGE")
class Hybrid(FullText):
    hybrid = True


class Grounding(unittest.TestCase):
    def test_unjustified_inferences(self):
        # Human judgments on fixed pairs. No live judge or extraction.
        pairs = [("本次不用缓存", "用户长期拒绝使用缓存"),
                 ("方案换成甲，再调整成乙", "用户性格优柔寡断"),
                 ("暂停版本发布", "因为预算不足暂停版本发布")]
        for quote, claim in pairs:
            with self.subTest(claim=claim), tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                key = "agy:sample"
                candidate = dict(section="sample", title="结论", fact=claim, event_date=day(),
                                 memory_type="fact", source_id=key, evidence_spans=[dict(turn_idx=0, quote=quote)])
                ext = ScriptedLLMProvider([json.dumps(dict(memory_candidates=[candidate], working_ops=[]))])
                nli = ScriptedLLMProvider(['{"verdict":"EXTRAPOLATED"}'])
                result = run_ingest_batch(v, [RawSessionInput(key, [Turn(1, day(), "user", quote)])],
                                          ext, nli, today=day())
                self.assertEqual(result["accepted"], 0)
                self.assertEqual([r["verdict"] for r in result["reject_details"]], ["EXTRAPOLATED"])
                for path in [v.profile_md, v.working_md, *v.observations_dir.glob("*.md")]:
                    if path.exists():
                        self.assertNotIn(claim, path.read_text())
