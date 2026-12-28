import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.collectors.codex_dsh import scan_codex
from memcore.ops.git_sync import git_sync_vault
from memcore.ops.forget_undo import forget_memory, inspect_forget_impact, undo_transaction
from memcore.ingest.reconciler import _mark_mem_id_superseded
from memcore.providers.llm import OpenAICompatibleProvider
from memcore.retrieval.pipeline import run_session_hook_recall_v4
from memcore.storage.runtime_db import open_runtime_db
from memcore.storage.index_sync import sync_index_db


class PrivacyOps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.observations_dir.mkdir()
        self.doc = self.v.observations_dir / "2030-01-01.md"
        self.doc.write_text("## 今日样本\n1. sample <!-- mem:id=abc type=fact status=active -->\n")

    def test_private_split(self):
        v = self.v
        p = v.root / "demo.jsonl"
        def row(role, text):
            return json.dumps(dict(type="response_item", payload=dict(type="message", role=role, content=text))) + "\n"
        p.write_text(row("user", "#私密 synthetic"))
        def scan(cursors):
            return scan_codex(0, cursors, str(p), v.root / "absent")[0]
        b = scan({})
        self.assertFalse(b.substantive)
        with p.open("a") as f:
            f.write(row("assistant", "HIDDEN") + row("user", "请帮我整理最近一周所有公开项目的任务安排和时间表"))
        new = scan({b.source_key: (b.mtime, b.size, b.last_line)})
        self.assertTrue(new.substantive)
        self.assertNotIn("HIDDEN", str(new.turns))

    def test_private_other_sources(self):
        from test_layout import compress_zstd
        from memcore.collectors.agy_claude import scan_antigravity, scan_claude
        from memcore.collectors.codex_dsh import scan_dsh
        from memcore.collectors.gemini import scan_gemini_takeout
        root = self.v.root
        p = root / "--demo" / "session" / "session.v4.jsonl.zstd"
        p.parent.mkdir(parents=True)
        public = "请整理接下来一个月的公开课程内容和所有公开资料"
        turns = [("user", "别记这轮"), ("assistant", "HIDDEN"), ("user", public)]
        for client in ("agy", "claude", "dsh"):
            with self.subTest(client=client):
                if client == "dsh" and compress_zstd(b"ok") is None:
                    self.skipTest("zstd unavailable on Python <3.14 without zstd CLI")
                rows = []
                for role, text in turns:
                    user = role == "user"
                    if client == "agy":
                        row = dict(type="USER_INPUT" if user else "PLANNER_RESPONSE",
                                   source="USER_EXPLICIT" if user else "MODEL", content=text)
                        scan = lambda cur: scan_antigravity(0, cur, agy_glob=str(p))
                    elif client == "claude":
                        row = dict(type=role, message=dict(content=text))
                        scan = lambda cur: scan_claude(0, cur, claude_glob=str(p))
                    else:
                        data = dict(source=dict(kind="user"), content=text) if user else dict(message=dict(content=text))
                        row = dict(type=role + "/message", data=data)
                        scan = lambda cur: scan_dsh(0, cur, dsh_sessions_dir=root)
                    rows.append(json.dumps(row))
                def write(lines):
                    raw = "\n".join(lines).encode()
                    p.write_bytes(compress_zstd(raw) if client == "dsh" else raw)
                write(rows[:1])
                first = scan({})[0]
                write(rows)
                second = scan({first.source_key:(first.mtime, first.size, first.last_line)})[0]
                self.assertEqual([t[2] for t in second.turns], [public])
        g = root / "MyActivity.json"
        g.write_text(json.dumps([
            dict(time="2030-01-01T00:00:00Z", title="Prompted #私密", safeHtmlItem=[dict(html="HIDDEN")]),
            dict(time="2030-01-01T00:01:00Z", title="Prompted " + public)]))
        self.assertEqual([t[2] for t in scan_gemini_takeout(str(g), 0, {})[0].turns], [public])

    def test_private_hook(self):
        sync_index_db(self.v, use_daemon=False)
        open_runtime_db(self.v.runtime_db).close()
        for phrase in ("#私密", "别记这轮"):
            run_session_hook_recall_v4("codex:test", phrase + " synthetic message", profile_dir=self.v.root, use_daemon=False)
        with sqlite3.connect(self.v.runtime_db) as db:
            self.assertFalse(db.execute("select * from hook_dedup").fetchall())
            self.assertFalse(db.execute("select * from recall_logs").fetchall())
        db.close()

    def test_git_staged(self):
        root = self.v.root
        def git(*args):
            return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Sandbox")
        git("config", "user.email", "test@example.invalid")
        git("add", ".")
        git("commit", "-qm", "initial")
        head = git("rev-parse", "HEAD")
        (root / "other.py").write_text("x")
        git("add", "other.py")
        self.v.working_md.write_text("sample")
        self.assertFalse(git_sync_vault(root, push=False)["ok"])
        self.assertEqual(git("rev-parse", "HEAD"), head)
        self.assertEqual(git("diff", "--cached", "--name-only"), "other.py")
        git("restore", "--staged", "other.py")
        self.assertTrue(git_sync_vault(root, push=False)["ok"])
        self.assertEqual(git("show", "--format=", "--name-only", "HEAD"), "working.md")

    def test_undo_conflict(self):
        tx = forget_memory(self.v, "abc", use_daemon=False)
        self.doc.write_text(self.doc.read_text().replace("sample", "manual"))
        with self.assertRaisesRegex(RuntimeError, "conflict"):
            undo_transaction(self.v, tx["tx_id"], use_daemon=False)
        self.assertIn("manual", self.doc.read_text())

    def test_forget_quoted_status_is_not_a_retraction(self):
        original = self.doc.read_text().replace("status=active", 'status=active reason="was status=retracted"')
        self.doc.write_text(original)
        sync_index_db(self.v, use_daemon=False)
        tx = forget_memory(self.v, "abc", use_daemon=False)
        self.assertFalse(tx["already_retracted"])
        with sqlite3.connect(self.v.index_db) as db:
            self.assertEqual(db.execute("SELECT status FROM chunks").fetchall(), [("retracted",)])
            self.assertFalse(db.execute("SELECT * FROM chunks_fts").fetchall())
        db.close()
        self.assertTrue(forget_memory(self.v, "abc", use_daemon=False)["already_retracted"])
        undo_transaction(self.v, tx["tx_id"], use_daemon=False)
        self.assertEqual(self.doc.read_text(), original)

    def test_forget_rejects_overriding_continuation_before_commit(self):
        original = self.doc.read_text().replace(" status=active", "") + "   <!-- mem:status=active -->\n"
        self.doc.write_text(original)
        sync_index_db(self.v, use_daemon=False)
        rev = self.v.index_rev_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "retraction"):
            forget_memory(self.v, "abc", use_daemon=False)
        self.assertEqual(self.doc.read_text(), original)
        self.assertEqual(self.v.index_rev_file.read_bytes(), rev)
        self.assertFalse((self.v.state_dir / "undo_log.jsonl").exists())

    def _snapshot(self):
        paths = (self.doc, self.v.state_dir / "undo_log.jsonl", self.v.ssot_rev_file,
                 self.v.index_db, self.v.index_rev_file, self.v.index_dir / "pending_batch.json")
        return tuple(p.read_bytes() if p.exists() else None for p in paths)

    def test_forget_ambiguous_identity(self):
        for entry in (
            'alpha <!-- mem:id=abc -->\n    <!-- mem:id=other -->',
            'alpha <!-- mem:id=other -->\n    tail <!-- mem:id=abc -->',
            'alpha <!-- mem:id=abc id=abc -->',
            'alpha <!-- mem:id=abc id=other -->\n2. beta <!-- mem:id=abc -->',
            'alpha <!-- mem:id=abc --> <!-- mem:ent=x -->',
            'alpha <!-- mem:id=abc status=retracted -->\n2. beta <!-- mem:\n id=abc status=retracted -->',
        ):
            with self.subTest(entry=entry):
                self.doc.write_text("## 今日样本\n1. " + entry)
                before = self._snapshot()
                for fn in (inspect_forget_impact, forget_memory):
                    with self.assertRaisesRegex(ValueError, "Ambiguous mem_id"):
                        fn(self.v, "abc")
                self.assertEqual(before, self._snapshot())

    def test_forget_continued_status_is_idempotent(self):
        self.doc.write_text('## 今日样本\n1. alpha <!-- mem:id=abc -->\n   <!-- mem:status="retracted" -->')
        sync_index_db(self.v, use_daemon=False)
        before = self._snapshot()
        self.assertTrue(forget_memory(self.v, "abc", use_daemon=False)["already_retracted"])
        self.assertEqual(before, self._snapshot())

    def test_forget_legacy_and_quoted_fields(self):
        fields = 'id="abc" note="ok by=x status=active" format=csv ent="a status=retracted"'
        for prefix in ("- ", "## 观察中\r\n- ", "## 今日样本\r\n1. alpha\r\n   "):
            with self.subTest(prefix=prefix):
                original = (prefix + 'tail <!-- mem:' + fields + ' reason="old id=abc" -->').encode()
                self.doc.write_bytes(original)
                sync_index_db(self.v, use_daemon=False)
                self.assertEqual(inspect_forget_impact(self.v, "abc")["target"]["status"], "active")
                tx = forget_memory(self.v, "abc", use_daemon=False)
                self.assertIn(fields + " status=retracted", self.doc.read_text())
                before = self._snapshot()
                self.assertTrue(forget_memory(self.v, "abc", use_daemon=False)["already_retracted"])
                self.assertEqual(before, self._snapshot())
                undo_transaction(self.v, tx["tx_id"], use_daemon=False)
                self.assertEqual(self.doc.read_bytes(), original)
                before = self._snapshot()
                self.assertTrue(undo_transaction(self.v, tx["tx_id"], use_daemon=False)["already_undone"])
                self.assertEqual(before, self._snapshot())

    def test_undo_rejects_new_continuation(self):
        tx = forget_memory(self.v, "abc", use_daemon=False)
        retracted = self.doc.read_bytes()
        for tag in ("status=active", "status=retracted", "id=other"):
            with self.subTest(tag=tag):
                self.doc.write_bytes(retracted + f"   <!-- mem:{tag} -->".encode())
                before = self._snapshot()
                with self.assertRaises((RuntimeError, ValueError)):
                    undo_transaction(self.v, tx["tx_id"], use_daemon=False)
                self.assertEqual(before, self._snapshot())

    def test_forget_unicode_line_boundaries(self):
        original = "## 今日样本\u20281. alpha <!-- mem:id=abc -->\u20282. beta <!-- mem:id=b -->".encode()
        self.doc.write_bytes(original)
        sync_index_db(self.v, use_daemon=False)
        tx = forget_memory(self.v, "abc", reason="one\u2028two", use_daemon=False)
        with sqlite3.connect(self.v.index_db) as db:
            self.assertEqual(db.execute("SELECT mem_id FROM chunks_fts").fetchall(), [("b",)])
        db.close()
        undo_transaction(self.v, tx["tx_id"], use_daemon=False)
        self.assertEqual(self.doc.read_bytes(), original)

    def test_forget_empty_entry_and_unclosed_quote(self):
        for body in ('<!-- mem:id=abc -->', 'alpha <!-- mem:id=abc reason="open -->'):
            with self.subTest(body=body):
                self.doc.write_text("## 今日样本\n1. " + body)
                sync_index_db(self.v, use_daemon=False)
                before = self._snapshot()
                with self.assertRaises(ValueError):
                    forget_memory(self.v, "abc", use_daemon=False)
                self.assertEqual(before, self._snapshot())

    def test_reason_roundtrip(self):
        reason = 'A > B -- "why"\nnext'
        original = self.doc.read_text()
        forget_memory(self.v, "abc", reason, use_daemon=False)
        for status in ("retracted", "superseded"):
            if status == "superseded":
                self.doc.write_text(_mark_mem_id_superseded(original, "abc", "def", "2030-01-01", reason)[0])
            sync_index_db(self.v, use_daemon=False)
            db = sqlite3.connect(self.v.index_db)
            self.assertEqual(db.execute("select mem_id,status from chunks").fetchall(), [("abc", status)])
            self.assertFalse(db.execute("select * from chunks_fts").fetchall())
            db.close()

    def test_outbound_and_endpoint(self):
        with patch("memcore.providers.llm.resolve_api_key", side_effect=AssertionError), patch(
                "urllib.request.urlopen") as send:
            send.return_value.__enter__.return_value.read.return_value = b'{"choices":[{"message":{"content":"ok"}}]}'
            for host in ("localhost", "127.0.0.1", "[::1]"):
                OpenAICompatibleProvider("http://" + host, "test").complete([])
                self.assertFalse(send.call_args.args[0].has_header("Authorization"))
            self.assertFalse(OpenAICompatibleProvider("https://custom.invalid", "test").api_key)
            llm = OpenAICompatibleProvider("https://custom.invalid", "test", api_key="synthetic")
            data = json.dumps({k: "DUMMY" for k in ("password","api_key","secret","token")})
            data += "\npassword: DUMMY\n" + "".join("&" + k + "=DUMMY" for k in
                ("X-Amz-Signature","X-Amz-Credential","X-Amz-Security-Token","OSSAccessKeyId",
                 "Signature","Expires","x-oss-signature","sig"))
            llm.complete([dict(role="user", content=data)])
            dest = self.v.root / "payload.json"
            dest.write_bytes(send.call_args.args[0].data)
            self.assertNotIn("DUMMY", dest.read_text())
