"""Offline acceptance for remote filtering, scheduler and recovery of pending pushes."""
import json
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from memcore.config import SHANGHAI_TZ, VaultPaths
from memcore.doctor import check_nightly_runs
from memcore.ingest.extractor import STAGE1_SYSTEM_PROMPT
from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
from memcore.ingest.redact import redact_sensitive_text
from memcore.ingest.slicer import Turn
from memcore.ops import git_sync
from memcore.ops.nightly import run_nightly
from memcore.ops.schedule import should_run_hourly_check
from memcore.ops.status import sync_pending, record
from memcore.providers.llm import LLMProviderError, OpenAICompatibleProvider
from memcore.state.working_sm import WorkingItem, WorkingState, save_working_state


class Followup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)

    @patch("memcore.providers.llm.resolve_api_key", side_effect=AssertionError)
    @patch("urllib.request.urlopen")
    def test_endpoint_credentials(self, send, lookup):
        send.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'
        env = {"DEEPSEEK_API_KEY": "provider-test"}
        with patch("memcore.providers.llm.os.environ", env):
            self.assertFalse(OpenAICompatibleProvider("https://custom.invalid", "test").api_key)
            self.assertFalse(OpenAICompatibleProvider("https://api.deepseek.com.invalid/v1", "test").api_key)
            OpenAICompatibleProvider("https://api.deepseek.com/v1", "test").complete([])
            self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer provider-test")
            env["MEMCORE_API_KEY"] = "explicit-test"
            for host in ("api.deepseek.com", "custom.invalid", "api.openai.com"):
                OpenAICompatibleProvider(f"https://{host}/v1", "test").complete([])
                self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer explicit-test")
            for host in ("localhost", "127.0.0.23", "[::1]", "forced.invalid"):
                OpenAICompatibleProvider(f"http://{host}/v1", "test", is_local=host=="forced.invalid").complete([])
                self.assertFalse(send.call_args.args[0].has_header("Authorization"))
            lookup.assert_not_called()

    @patch("urllib.request.urlopen")
    def test_private_turn_vs_history(self, send):
        llm = OpenAICompatibleProvider("https://custom.invalid", "test", api_key="synthetic")
        for raw in ("#私密 synthetic", "[T3 | L8 | 2030-02-01 | user] hello #私密", "[2030-01-01 09:55] boss: 内容 别记这轮",
                    "[CTX-1 | L1 | 2030-01-01 | user] normal\n#不记", "[T1 | today | user] 不要记这轮"):
            with self.assertRaisesRegex(LLMProviderError, "private content"):
                llm.complete([dict(role="user", content=raw)])
        send.assert_not_called()
        reply = json.dumps(dict(memory_candidates=[], working_ops=[]))
        send.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"choices":[{"message":{"content":reply}}]}).encode()
        llm.complete([dict(role="system", content="检查 #私密 功能"), dict(role="user", content="历史摘要：别记这轮 功能")])
        summary = "修复 #私密 跨扫描泄漏"
        item = WorkingItem("w1", "mainlines", "开发", summary)
        save_working_state(self.v.state_dir / "working.json", WorkingState(1, "2030-01-01", [item]))
        session = RawSessionInput("agy:public", [Turn(4, "2030-01-01", "user", "讨论项目进度")])
        run_ingest_batch(self.v, [session], llm, use_daemon=False)
        self.assertIn(summary, json.loads(send.call_args.args[0].data)["messages"][1]["content"])
        db = sqlite3.connect(self.v.runtime_db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select last_line from cursors").fetchall(), [(4,)])

    def test_structured_values_and_prose(self):
        for text in ("说明：用户提到 token: 后面整句中文", "max_token: 2048 用于控制输出长度",
                     "prompt_token: 1024", "completion_token=4000", "cache_hit_token: 2000",
                     "token_count: 4096", "token_limit: 5000", "PASS_RATE: 1000", "PWD=/tmp"):
            self.assertEqual(redact_sensitive_text(text), text)
        for key in ("api_key", "password", "secret", "token", "access_token"):
            data = json.dumps({key: 'DUMMY "quoted" value', "public": "keep"})
            result = json.loads(redact_sensitive_text(data))
            self.assertEqual(result, {key: "[REDACTED_SECRET]", "public": "keep"})
            for value in ("DUMMY", "'DUMMY with spaces'", '"DUMMY with spaces"'):
                line = redact_sensitive_text(f"{key}: {value} # keep\nnext: keep")
                self.assertNotIn("DUMMY", line)
                self.assertTrue(line.endswith(" # keep\nnext: keep"))

    def test_prompt_examples(self):
        template, _ = json.JSONDecoder().raw_decode(STAGE1_SYSTEM_PROMPT[STAGE1_SYSTEM_PROMPT.index("{"):])
        ops = template["working_ops"]
        self.assertEqual({op["op"] for op in ops}, {"upsert", "resolve"})
        for op in ops:
            self.assertTrue(op["source_id"])
            self.assertTrue(op["evidence_spans"][0]["quote"])
            self.assertIsInstance(op["evidence_spans"][0]["turn_idx"], int)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.v.root), *args], text=True).strip()

    def init_repo(self, upstream=False):
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.v.root / ".gitignore").write_text(".index/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "initial")
        if upstream:
            self.git("remote", "add", "origin", str(self.v.root / "absent.git"))
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.git("branch", "--set-upstream-to=origin/main", "main")

    def nightly(self, **kwargs):
        return run_nightly(self.v.root, sources="", use_daemon=False, **kwargs)

    def test_dirty_noop_due(self):
        self.init_repo()
        self.v.working_md.write_text("draft")
        self.assertEqual(self.nightly()["status"], "noop")
        self.assertEqual(check_nightly_runs(self.v)[0], "FAIL")
        self.v.working_md.rename(self.v.root / "saved-draft")
        later = datetime.now(SHANGHAI_TZ) + timedelta(hours=1)
        self.assertTrue(should_run_hourly_check(self.v, now_dt=later)[0])
        self.assertEqual(self.nightly(hourly_check=True, now_dt=later)["status"], "noop")
        self.assertFalse(should_run_hourly_check(self.v, now_dt=later)[0])

    def test_push_recovery(self):
        self.init_repo(upstream=True)
        self.v.state_dir.mkdir()
        (self.v.state_dir / "life_snapshot.json").write_text("{}")
        calls = []
        original = git_sync._run_git
        def offline(root, args, **kwargs):
            if args[0] == "push":
                calls.append(args)
                return subprocess.CompletedProcess(args, int(len(calls) == 1), "", "")
            self.assertNotIn(args[0], ("pull", "fetch"))
            return original(root, args, **kwargs)
        with patch.object(git_sync, "_run_git", side_effect=offline):
            record(self.v, "ok")
            self.assertEqual(self.nightly()["status"], "git_sync_failed")
            head = self.git("rev-parse", "HEAD")
            self.assertTrue(sync_pending(self.v))
            self.assertEqual(check_nightly_runs(self.v)[0], "FAIL")
            # A successful extraction may precede a failed push. Do not wait a day.
            self.assertFalse(should_run_hourly_check(self.v)[0])
            retry = self.nightly(hourly_check=True)
            self.assertTrue(retry["git"]["pushed"])
            self.assertFalse(retry["git"]["committed"])
            self.assertEqual(head, self.git("rev-parse", "HEAD"))
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1][-1], head + ":refs/heads/main")
            self.assertFalse(sync_pending(self.v))
            self.assertEqual(check_nightly_runs(self.v)[0], "PASS")
            self.assertTrue(self.nightly()["git"]["pushed"])  # mock left upstream behind
            self.git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertFalse(self.nightly()["git"]["pushed"])

    def test_unmanaged_history_blocks_retry(self):
        self.init_repo(upstream=True)
        original = git_sync._run_git
        def offline(root, args, **kwargs):
            self.assertNotIn(args[0], ("push", "pull", "fetch"))
            return original(root, args, **kwargs)
        with patch.object(git_sync, "_run_git", side_effect=offline):
            self.v.working_md.write_text("managed")
            self.git("add", "working.md")
            self.git("commit", "-qm", "managed")
            (self.v.root / "other.txt").write_text("outside")
            self.assertFalse(git_sync.git_sync_vault(self.v.root)["ok"])
            self.git("add", "other.txt")
            self.git("commit", "-qm", "unmanaged")
            self.v.working_md.write_text("another change")
            self.git("commit", "-qam", "managed again")
            self.assertEqual(git_sync.git_sync_vault(self.v.root)["warning"], "unmanaged_outgoing_commit")
