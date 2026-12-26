"""M4.5-A regression tests. All databases, service sockets and model files are temporary."""
from __future__ import annotations

import io
import json
import os
import importlib.metadata
import tomllib
import sqlite3
import tempfile
from memcore.platform.ipc import temp_ipc_dir, endpoint_exists
import threading
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import memcore
from bench_fixture import passing_bench
from memcore import cli, timeutil
from memcore.collectors.models import iso_to_shanghai, ms_to_shanghai
from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.ingest.extractor import MemoryCandidate
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.reconciler import ReconcileFailClosedError, reconcile_candidates
from memcore.ingest.slicer import Turn
from memcore.ingest.usage import _run_timestamp_for_day
from memcore.model_identity import ModelMismatch, disk_identity, index_identity
from memcore.ops.launchd import build_daemon_plist
from memcore.ops.schedule import should_run_hourly_check
from memcore.providers.llm import DailyBudgetExceededError, ScriptedLLMProvider
from memcore.providers.reservation import PromptReservation
from memcore.retrieval import bench_perf, bench_runner, client
from memcore.retrieval.bench_gate import evaluate_bench_result, suite_digest, SUITE_SHA256
from memcore.retrieval.pipeline import retrieve_v4
from memcore.storage.crash_protocol import FourStepCommitter, reconcile_crash_state
from memcore.storage.index_db import sync_index_db
from memcore.storage.runtime_db import open_runtime_db, prune_old_logs
from memcore.version import SOURCE_VERSION

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "tests/benchmarks/retrieval_bench.json"
DAY = "2026-12-22"


class KernelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=temp_ipc_dir())
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.v.config_toml.write_text('[vault]\ntimezone_offset_hours=-5\nembed_model_tag="custom"\n', encoding="utf-8")

    def test_version(self):
        project = ROOT / "pyproject.toml"
        if project.is_file():
            declared = tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
        else:
            declared = importlib.metadata.version("memcore")
        self.assertEqual(memcore.__version__, declared)
        self.assertEqual(SOURCE_VERSION, declared)

    def test_midnight(self):
        utc = datetime(2026, 12, 23, 4, 30, tzinfo=timezone.utc)
        self.assertEqual(timeutil.resolve_vault_tz({}), SHANGHAI_TZ)
        for value, minutes in [(0, 0), (-5, -300), (5.5, 330), (8, 480)]:
            cfg = {"vault": {"timezone_offset_hours": value}}
            self.assertEqual(timeutil.as_local(utc, cfg).utcoffset(), timedelta(minutes=minutes))
        with patch.dict(os.environ, TZ="UTC"):
            self.assertEqual(timeutil.resolve_vault_tz({"vault": {"timezone_offset_hours": "local"}})
                             .utcoffset(utc), timedelta(0))
        with closing(open_runtime_db(self.v.runtime_db)) as db, db:
            db.execute("INSERT INTO runs(run_at) VALUES (?)", (DAY + " 16:00:00",))
        self.assertFalse(should_run_hourly_check(self.v, utc - timedelta(minutes=1))[0])
        self.assertTrue(should_run_hourly_check(self.v, utc)[0])

        @timeutil.vault_clock
        def exercise(paths):
            self.assertEqual(iso_to_shanghai("2026-12-23T12:30:00+08:00"), DAY + " 23:30")
            self.assertEqual(ms_to_shanghai(utc.timestamp() * 1000), DAY + " 23:30")
            hold = PromptReservation(paths.runtime_db, DAY, 100)
            with patch("memcore.timeutil.datetime") as clock:
                clock.now.side_effect = lambda tz: utc.astimezone(tz)
                self.assertEqual(timeutil.today_local_str(), DAY)
                hold.adjust(50, admission=True)
                with closing(open_runtime_db(paths.runtime_db)) as conn:
                    prune_old_logs(conn)
                    self.assertIsNotNone(conn.execute("SELECT 1 FROM meta WHERE key=?", (hold.key,)).fetchone())
                clock.now.side_effect = lambda tz: (utc + timedelta(minutes=30)).astimezone(tz)
                self.assertEqual(timeutil.today_local_str(), "2026-12-23")
                with self.assertRaises(DailyBudgetExceededError):
                    hold.adjust(1, admission=True)
                self.assertTrue(_run_timestamp_for_day(DAY, None).startswith(DAY))
        exercise(self.v)
        self.assertEqual(timeutil.resolve_vault_tz(), SHANGHAI_TZ)

    def seed(self, n=1):
        self.v.embed_model_dir.mkdir(parents=True)
        self.weights = self.v.embed_model_dir / "model_quantized.onnx"
        self.weights.write_bytes(b"model-A")
        (self.v.embed_model_dir / "tokenizer.json").write_bytes(b"tok")
        self.a = disk_identity(self.v)
        self.obs = self.v.observations_dir / (DAY + ".md")
        self.obs.write_text("# 观察日志\n\n## 今日样本\n\n" + "".join(
            f"{i}. **压测约定。** 我之前确定压测必须运行第{i}轮。 <!-- mem:id=20261222-{i:06d} type=fact -->\n"
            for i in range(1, n + 1)), encoding="utf-8")
        with patch.object(client, "daemon_rpc", side_effect=self.responses()):
            self.assertEqual(sync_index_db(self.v)["embedded"], n)

    def responses(self, switch=999, model=None):
        count = 0

        def rpc(req, *args, **kwargs):
            nonlocal count
            count += int(req["op"] == "embed")
            fp = (model or self.a).fingerprint
            if req["op"] == "embed" and count >= switch:
                fp = "other"
            return dict(ok=True, model="custom", model_tag="custom", model_fingerprint=fp,
                        dim=2, vectors=[[1., 0.] for _ in req.get("texts", [])])
        return rpc

    def test_legacy_backfill_change_and_rollback(self):
        self.seed(17)
        with closing(sqlite3.connect(self.v.index_db)) as db, db:
            db.execute("DELETE FROM meta WHERE key='embed_model_fingerprint'")
        with patch.object(client, "daemon_rpc", side_effect=self.responses()):
            self.assertEqual(sync_index_db(self.v)["newly_embedded"], 0)
        with closing(sqlite3.connect(self.v.index_db)) as db:
            self.assertEqual(index_identity(db), self.a)
        self.weights.write_bytes(b"model-B")
        b = disk_identity(self.v)
        self.assertNotEqual(self.a, b)
        for rpc in [self.responses(), self.responses(2, b)]:
            with patch.object(client, "daemon_rpc", side_effect=rpc), self.assertRaises(ModelMismatch):
                sync_index_db(self.v)
            with closing(sqlite3.connect(self.v.index_db)) as db:
                self.assertEqual(index_identity(db), self.a)
        with patch.object(client, "daemon_rpc", side_effect=self.responses(model=b)):
            self.assertEqual(sync_index_db(self.v)["newly_embedded"], 17)
        self.v.config_toml.write_text('[vault]\nquery_prefix="other"\nembed_model_tag="custom"', encoding="utf-8")
        self.assertNotEqual(disk_identity(self.v).fingerprint, b.fingerprint)
        self.assertEqual(sync_index_db(self.v, use_daemon=False)["embedded"], 0)
        self.v.config_toml.write_text('[vault]\nembed_pooling="mean"', encoding="utf-8")
        with self.assertRaises(ValueError):
            disk_identity(self.v)

    def test_same_dim_query_falls_back_both_directions(self):
        import numpy as np
        from memcore.retrieval.daemon import EmbedUnixServer
        from memcore.retrieval.daemon_engine import ChunkMatrixCache
        self.seed()
        self.weights.write_bytes(b"model-B")
        b = disk_identity(self.v)
        for running in (self.a, b):
            cache = ChunkMatrixCache(self.v.index_db, self.v.index_rev_file, 2, *running,
                                     check_disk=lambda: disk_identity(self.v))
            encoder = Mock(model_tag=running.tag, model_fingerprint=running.fingerprint, dim=2)
            encoder.embed_array.return_value = np.array([[1., 0.]])
            with EmbedUnixServer(self.v.sock_path, encoder, cache) as server:
                thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
                thread.start()
                try:
                    h = client.health_via_daemon(self.v.sock_path)
                    self.assertEqual((h["model"], h["model_fingerprint"]), running)
                    self.assertEqual((h["package_path"], h["version"]), (memcore.__file__, memcore.__version__))
                    res = retrieve_v4("我之前确定压测必须运行第几轮", profile_dir=self.v.root)
                    self.assertEqual(res["mode"], "bm25_fallback")
                    self.assertTrue(res["hits"])
                finally:
                    server.shutdown()
                    thread.join()
            self.assertFalse(endpoint_exists(self.v.sock_path))

    def test_reconciler_switch_before_judge_and_no_cursors(self):
        self.seed()
        candidate = MemoryCandidate("sample", "agy:t", "L1", DAY, "fact", "压测约定", "压测必须运行十轮")
        for switch in (1, 2):
            with patch.object(client, "daemon_rpc", side_effect=self.responses(switch)), \
                    patch("memcore.ingest.reconciler.find_related_active") as compare:
                with self.assertRaises(ReconcileFailClosedError):
                    reconcile_candidates([candidate] * 17, self.v, Mock(), use_daemon=True)
                compare.assert_not_called()
        fact = dict(section="sample", source_id="agy:t", event_date=DAY, memory_type="fact",
                    title=candidate.title, fact=candidate.fact, evidence_spans=[dict(turn_idx=0, quote=candidate.fact)])
        raw = RawSessionInput("agy:t", [Turn(1, DAY, "user", candidate.fact)])
        with patch.object(client, "daemon_rpc", side_effect=self.responses(1)):
            with self.assertRaisesRegex(ReconcileFailClosedError, "identity"):
                run_ingest_batch(self.v, [raw], ScriptedLLMProvider([json.dumps(dict(
                    memory_candidates=[fact], working_ops=[], profile_proposals=[]))]),
                    nli_provider=ScriptedLLMProvider(['{"verdict":"ENTAILED"}']), use_daemon=True, today=DAY)
        self.weights.write_bytes(b"model-B")
        with patch.object(client, "daemon_rpc", side_effect=self.responses(model=disk_identity(self.v))):
            with self.assertRaises(ReconcileFailClosedError):
                run_ingest_batch(self.v, [raw], Mock(), use_daemon=True)
        self.assert_no_cursors()

    def test_nightly_mismatch_including_skipped_sessions(self):
        from memcore.collectors.models import SessionBatch
        from memcore.ops.nightly import run_nightly
        self.seed()
        self.weights.write_bytes(b"model-B")
        sessions = [SessionBatch("agy:" + name, "antigravity", "", "", 1, 1, 1,
                                 [(DAY, "user", "请确认新的工程约束")], "test", active)
                    for name, active in (("skip", False), ("real", True))]
        provider = Mock()
        with patch.object(client, "daemon_rpc", side_effect=self.responses()), \
                patch("memcore.ops.nightly.scan_antigravity", return_value=sessions):
            result = run_nightly(self.v.root, no_commit=True, provider=provider, sources="agy")
        self.assertEqual(result["status"], "reconcile_fail_closed")
        self.assertEqual(result["batches_run"], 0)
        self.assertFalse(provider.mock_calls)
        self.assert_no_cursors()

    def assert_no_cursors(self):
        with closing(open_runtime_db(self.v.runtime_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cursors").fetchone()[0], 0)
        self.assertFalse((self.v.state_dir / "cursors.json").exists())

    def test_recovery_does_not_advance_under_other_model(self):
        self.seed()

        def swap(step):
            if step == "after_step1":
                self.weights.write_bytes(b"model-B")
        with patch.object(client, "daemon_rpc", side_effect=self.responses()):
            with self.assertRaises(ModelMismatch):
                FourStepCommitter(self.v, fault_injector=swap).commit(cursor_updates=[dict(source_key="agy:t")])
            with self.assertRaises(ModelMismatch):
                reconcile_crash_state(self.v)
        self.assert_no_cursors()

    def test_launch_configuration(self):
        args = lambda: build_daemon_plist(self.v.root)["ProgramArguments"]
        self.assertNotIn("--reranker-dir", args())
        self.v.config_toml.write_text('[vault]\nembed_model_dir="vectors"\n[reranker]\nenabled=true\nmodel_dir="rr"', encoding="utf-8")
        self.assertIn(str(self.v.root / "vectors"), args())
        self.assertNotIn("--reranker-dir", args())
        rr = self.v.root / "rr"
        rr.mkdir()
        for f in ("tokenizer.json", "model.onnx"):
            (rr / f).touch()
        self.assertIn(str(rr), args())


class GateTests(unittest.TestCase):
    def test_gate_and_cli_failure(self):
        self.assertIsNone(bench_runner._pct([], .95))
        for rr in (True, False):
            self.assertEqual(evaluate_bench_result(passing_bench(rr))[0], "PASS")
        for key, value in [
            ("q1_mrr", .90), ("total_cases", 75), ("failures", None), ("q3_current", "5/6"),
            ("all_active_in_proc_ms.p50", None), ("hook_wall_ms.p95", 200),
            ("hook_wall_ms.modes", {"bm25_fallback": 24}), ("rerank_triggered.n", 1),
            ("rerank_triggered.in_proc_p95_ms", 55), ("reranker_loaded", None),
        ]:
            rr = key.startswith("rerank")
            data = passing_bench(rr)
            if key == "failures":
                del data[key]
            elif "." in key:
                part, field = key.split(".")
                data[part][field] = value
            else:
                data[key] = value
            if key == "rerank_triggered.n":
                data["all_active_in_proc_ms"]["modes"] = {"hybrid_v4": 99, "hybrid_rerank": 1}
            self.assertEqual(evaluate_bench_result(data)[0], "FAIL", key)
            args = ["bench", "--bench-file", "b", "--model-dir", "m", "--demo-vault", "v"]
            with patch.object(bench_runner, "run_retrieval_benchmark", return_value=data), redirect_stdout(io.StringIO()):
                self.assertNotEqual(cli.main(args + (["--reranker-dir", "rr"] if rr else [])), 0, key)

    def test_frozen_suite_and_positive_q3(self):
        bench = json.loads(BENCH.read_text(encoding="utf-8"))
        self.assertEqual(suite_digest(bench), SUITE_SHA256)
        for case in bench["q3_bitemporal"]:
            expected = case.get("expect_ids", [])
            self.assertEqual(bool(expected), case["name"].startswith("superseded"))
            self.assertEqual(bench_runner.check_q3(case, []), ([], sorted(expected)))
            hits = [dict(mem_id=k, text="current") for k in expected]
            self.assertEqual(bench_runner.check_q3(case, hits), ([], []))
            hits.append(dict(mem_id=case["forbid_ids"][0], text=""))
            self.assertTrue(bench_runner.check_q3(case, hits)[0])
        bench["q2_hard_negative"][-1] = bench["q2_hard_negative"][0]
        self.assertNotEqual(suite_digest(bench), SUITE_SHA256)

    def test_repetition_and_timeout_accounting(self):
        bench = json.loads(BENCH.read_text(encoding="utf-8"))
        cases = bench_perf.workload(bench["q1_positive"])
        normal = dict(mode="hybrid_rerank", reranker_used=True, rerank_ms=2)
        fallback = dict(mode="bm25_fallback", trace=dict(daemon_timeout=True))
        modes = [normal] * 4 + [fallback, dict(mode="policy_short_circuit")] + [normal] * 100
        with patch.object(bench_perf, "retrieve_v4", side_effect=modes):
            perf = bench_perf.measure(cases, Mock(), True, 100, 102, 4)
        sample = perf["all_active_in_proc_ms"]
        self.assertEqual((sample["n"], sample["timeouts"], perf["rerank_triggered"]["n"]), (102, 1, 100))
        self.assertEqual(sample["modes"]["policy_short_circuit"], 1)
        self.assertFalse(set(perf) & {"total_cases", "case_counts", "q1_mrr", "correctness_modes"})
