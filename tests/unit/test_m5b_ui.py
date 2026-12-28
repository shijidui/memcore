"""Exercise identical HTTP contracts over memory streams and real loopback."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from http.client import HTTPConnection, HTTPResponse
from importlib.resources import files
import io
import json
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.storage.index_db import sync_index_db
from memcore.ui.api import Settings, UIApp
from memcore.ui.auth import Session
from memcore.ui.server import Handler, UIServer
from test_layout import PYTHON_ENV
from test_m5b_tx_git import GitVaultFixture

MARK = "bodyCanary903"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")


class Vault(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.doc = self.v.observations_dir / "2030-01-01.md"
        self.doc.write_text("## 今日样本\n1. **园区能源创新赛** 光伏热斑和教学楼控能仿真方案 " + MARK + " <!-- mem:id=m ent=a -->\n", encoding="utf-8")
        self.v.profile_md.write_text("## 1 基本\n## 8 私有\n## 9 提案\n- [ ] A | 一\n- [ ] B | 二\n", encoding="utf-8")
        self.app = UIApp(Settings(self.v, False))
        self.port = 12345
        self.server = SimpleNamespace(server_port=self.port, app=self.app)


class Wire:
    def request(self, path, status=200, body=None, method="POST", **extra):
        data = json.dumps(body or {}).encode() if method == "POST" else b""
        headers = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json",
                   "Content-Length": str(len(data)), **extra}
        if getattr(self, "token", None):
            headers.setdefault("X-MemCore-Session", self.token)
        res = self.send(method, path, headers, data)
        self.assertEqual(res.status, status)
        for k, v in {"Cache-Control": "no-store", "Pragma": "no-cache", "X-Frame-Options": "DENY",
                     "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                     "Cross-Origin-Resource-Policy": "same-origin", "Content-Security-Policy": CSP}.items():
            self.assertEqual(res.getheader(k), v)
        raw = res.read().decode()
        return json.loads(raw) if "application/json" in res.getheader("Content-Type") else raw

    def login(self):
        launch = {"token": self.app.session.launch_token}
        self.token = self.request("/api/session", body=launch)["session"]
        self.request("/api/session", 403, launch)
        return launch["token"]

    def test_boundary(self):
        for path, method in [("/", "GET"), ("/static/app.js", "GET"), ("/api/session", "POST"), ("/api/health", "POST")]:
            for host in ("example.invalid", "localhost:0", f"127.0.0.1:{self.port}.example.invalid"):
                self.request(path, 403, method=method, Host=host)
        for path in ("/", "/static/styles.css", "/static/app.js"):
            page = self.request(path, method="GET", Host=f"localhost:{self.port}")
            self.assertNotIn(MARK, page)
            self.assertNotIn(self.app.session.launch_token, page)
        for path in ("/static/../api.py", "/static/%2e%2e/api.py", "/static/index.html", "/favicon.ico"):
            self.request(path, 404, method="GET")
        for path in ("/api/health", "/api/profile", "/api/shutdown", "/api/unknown"):
            self.request(path, 403)
        self.request("/api/session", 403, {"token": "bad"})
        self.login()
        self.request("/api/health", 403, **{"X-MemCore-Session": "bad"})
        self.request("/api/health", 403, Origin="https://example.invalid")
        self.request("/api/health", 403, **{"Sec-Fetch-Site": "same-site"})
        self.request("/api/health", Origin=f"http://127.0.0.1:{self.port}", **{"Sec-Fetch-Site": "same-origin"})
        self.request("/api/health", 405, method="GET")
        self.request("/", 405, method="PUT")
        self.request("/api/unknown", 404)
        self.request("/api/health", 413, **{"Content-Length": "262145"})

    def test_no_logs_and_stale_window(self):
        out = io.StringIO()
        with redirect_stderr(out), redirect_stdout(out):
            key = self.login()
            self.request("/badPath903?q=queryCanary903", 404, method="GET")
            self.request("/api/search", body={"query": "queryCanary903"})
            self.assertIn(MARK, str(self.request("/api/timeline", body={"mem_id": "m"})))
            a, b = (self.request("/api/profile") for _ in range(2))
            self.assertNotIn("私有", str(a))
            self.request("/api/proposals/approve", body=dict(section=1, proposal_id=a["proposals"][0]["proposal_id"],
                                                            expected_profile_sha256=a["profile_sha256"]))
            before = self.v.profile_md.read_bytes()
            self.request("/api/proposals/reject", 409, dict(proposal_id=b["proposals"][1]["proposal_id"],
                                                           expected_profile_sha256=b["profile_sha256"]))
            self.assertEqual(before, self.v.profile_md.read_bytes())
        for secret in (MARK, "badPath903", "queryCanary903", key, self.token, str(self.v.root)):
            self.assertNotIn(secret, out.getvalue())


class InProcess(Wire, Vault):
    def send(self, method, path, headers, data):
        start = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        buf = io.BytesIO()
        fake = SimpleNamespace(settimeout=lambda t: None, sendall=buf.write,
                               makefile=lambda *args: io.BytesIO((start + "\r\n").encode() + data))
        Handler(fake, ("127.0.0.1", 1), self.server)
        buf.seek(0)
        response = HTTPResponse(SimpleNamespace(makefile=lambda *a: buf))
        response.begin()
        return response

    def test_idle_and_replay_race(self):
        now = 0
        session = self.app.session = Session(10, lambda: now)
        launch = session.launch_token
        with ThreadPoolExecutor(4) as pool:
            tokens = list(filter(None, pool.map(session.exchange, [launch] * 8)))
        self.token, = tokens
        now = 4
        self.request("/api/health")
        self.request("/api/profile", **{"X-MemCore-Poll": "1"})
        self.request("/api/profile", 403, **{"X-MemCore-Session": "bad"})
        self.assertEqual(session.remaining(), 6)
        self.request("/api/profile")
        self.assertEqual(session.remaining(), 10)
        now = 14
        self.request("/api/profile", 403)

    def test_reject_ambiguous_headers_and_sanitize_errors(self):
        self.login()
        for key, value in (("host", "example.invalid"), ("content-length", "0"),
                           ("Transfer-Encoding", "chunked"), ("x-memcore-session", self.token)):
            self.request("/api/health", 403 if key in ("host", "x-memcore-session") else 400, **{key: value})
        self.request("//static/app.js", 404, method="GET")
        self.request("/api/session", 403, {"token": "非法令牌"})
        with patch("memcore.ui.api.run_doctor", side_effect=RuntimeError(MARK)):
            self.assertEqual(self.request("/api/overview", 500), {"code": "operation_failed"})
        page = self.request("/api/profile")
        item = dict(expected_profile_sha256=page["profile_sha256"], proposal_id=page["proposals"][0]["proposal_id"])
        for invalid in (dict(section=True), dict(section=2), dict(section=1, custom_text="x\n## 8")):
            self.request("/api/proposals/approve", 400, dict(item, **invalid))
        self.request("/api/proposals/reject", 400, {"proposal_id": item["proposal_id"]})
        self.assertEqual(self.request("/api/profile"), page)

    def test_short_idle_watchdog(self):
        app = UIApp(Settings(self.v, False), idle_seconds=.03)
        stopped = threading.Event()
        fake = SimpleNamespace(app=app, _closed=threading.Event(), shutdown=stopped.set)
        thread = threading.Thread(target=UIServer._watch, args=(fake,), daemon=True)
        thread.start()
        self.assertTrue(stopped.wait(2))
        self.assertEqual(app.session.remaining(), 0)
        self.assertIsNone(app.session.exchange(app.session.launch_token))

    def test_read_projections(self):
        self.login()
        sync_index_db(self.v, use_daemon=False)
        with patch("memcore.ui.api.run_doctor", return_value=[("sqlite-index", "PASS", MARK)]) as doctor:
            data = self.request("/api/overview")
            doctor.assert_called_once_with(self.v.root, use_daemon=False)
            self.assertEqual(data["counts"], dict(PASS=1, WARN=0, FAIL=0))
            self.assertNotIn(MARK, str(data))
            self.assertEqual(data["pending_proposals"], 2)
            self.assertTrue(set(data["clients"].values()) <= {"connected", "partial", "not_connected"})
        q = {"query": "我之前的园区能源创新赛光伏热斑和教学楼控能仿真方案"}
        result = self.request("/api/search", body=q)
        self.assertEqual(set(result["trace"]), {"mode", "skip_reason", "reranker_used", "policy_pruned",
                                                "elapsed_ms", "query_entities", "cwd_entities", "query_tokens"})
        self.assertIn(MARK, result["hits"][0]["fact"])
        self.doc.write_text(self.doc.read_text(encoding="utf-8").replace("ent=a", "ent=a status=retracted"), encoding="utf-8")
        self.assertEqual(self.request("/api/search", body=q)["hits"], [])
        self.assertEqual(self.request("/api/working")["items"], [])
        (self.v.observations_dir / "2030-01-10.md").write_text("## 今日样本\n1. **中旬记录** 测试区间过滤 <!-- mem:id=m2 ent=b -->\n", encoding="utf-8")
        (self.v.observations_dir / "2030-01-20.md").write_text("## 今日样本\n1. **下旬记录** 最新记录 <!-- mem:id=m3 ent=b -->\n", encoding="utf-8")
        full = self.request("/api/memories/list", body={"status": "active"})
        self.assertEqual(full["date_bounds"], {"min": "2030-01-10", "max": "2030-01-20"})
        rng = self.request("/api/memories/list", body={"status": "active", "date_from": "2030-01-10", "date_to": "2030-01-15"})
        self.assertEqual([r["mem_id"] for r in rng["items"]], ["m2"])
        self.assertEqual([r["mem_id"] for r in self.request("/api/memories/list", body={"status": "active", "date_from": "2030-01-15"})["items"]], ["m3"])
        self.assertEqual(self.request("/api/memories/list", body={"status": "active", "date_to": "2030-01-05"})["items"], [])
        self.assertNotIn(MARK, str(self.request("/api/memories/list", body={"status": "all", "date_from": "2030-01-01", "date_to": "2030-01-01"})))
        for bad in ({"date_from": "2030-02-30"}, {"date_to": "not-a-date"}, {"date_from": "2030-01-20", "date_to": "2030-01-10"}):
            self.request("/api/memories/list", 400, bad)
        fr = self.request("/api/memories/freshness", body={"mem_ids": ["m", "m2", "missing"]})["items"]
        self.assertTrue(fr["m"]["body_redacted"] and MARK not in str(fr["m"]))
        self.assertEqual(fr["m2"]["status"], "active")
        self.assertIsNone(fr["missing"])
        self.request("/api/memories/freshness", 400, {"mem_ids": []})
        self.request("/api/memories/freshness", 400, {"mem_ids": ["ok", 1]})
        self.request("/api/shutdown")
        self.assertTrue(self.app.stopping.is_set())

    def test_drift_and_redaction(self):
        self.login()
        arg = {"mem_id": "m"}
        digest = self.request("/api/forget/preview", body=arg)["impact_digest"]
        self.request("/api/forget", 400, arg)
        self.request("/api/forget", 400, dict(arg, hard=True, expected_impact_digest=digest))
        self.request("/api/proposals/approve", 400, {"section": 1})
        (self.v.observations_dir / "other.md").write_text("## 今日样本\n1. 上游 <!-- mem:id=old status=superseded by=m -->", encoding="utf-8")
        stale = self.request("/api/forget", 409, dict(arg, expected_impact_digest=digest))
        self.assertEqual(stale["code"], "forget_impact_stale")
        self.assertNotIn("retracted", self.doc.read_text(encoding="utf-8"))
        fresh = self.request("/api/forget/preview", body=arg)["impact_digest"]
        result = self.request("/api/forget", body=dict(arg, reason="hide@example.invalid", expected_impact_digest=fresh))
        self.assertIn("[REDACTED_EMAIL]", self.doc.read_text(encoding="utf-8"))
        self.request("/api/timeline", 400, dict(arg, allow_retracted_history=True))
        self.assertNotIn(MARK, str(self.request("/api/timeline", body=arg)))
        self.assertEqual(self.request("/api/timeline", body={"query": MARK})["items"], [])
        self.assertIn(MARK, str(UIApp(Settings(self.v, False, True)).dispatch("/api/timeline", arg)))
        row, = self.request("/api/undo/list")["items"]
        self.assertEqual(set(row), {"tx_id", "mem_id", "doc_path", "ts", "undone", "undone_at"})
        self.assertNotIn(MARK, str(row))
        self.doc.write_text(self.doc.read_text(encoding="utf-8").replace(MARK, "drift"), encoding="utf-8")
        self.request("/api/undo", 409, {"tx_id": result["tx_id"]})

    def test_assets_and_imports(self):
        assets = files("memcore.ui").joinpath("static")
        self.assertEqual(sorted(p.name for p in assets.iterdir()), ["app.js", "index.html", "styles.css"])
        js, css, html = [assets.joinpath(n).read_text(encoding="utf-8") for n in ("app.js", "styles.css", "index.html")]
        self.assertNotRegex(js, r"document\.write|\beval\s*\(|fetch\(\s*[\"']https?://")
        self.assertRegex(js, r'history\.replaceState\(\s*null\s*,\s*""\s*,\s*"/"\s*\)')
        self.assertIn(".showModal()", js)
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        self.assertIn('<link rel="stylesheet" href="/static/styles.css">', html)
        self.assertIn('<script src="/static/app.js" type="module"></script>', html)
        self.assertNotRegex(html, r'<script(?! src=)|style=|aria-modal|role="dialog"|https?://')
        for selector in ("dialog:modal", "dialog::backdrop"):
            self.assertRegex(css, selector + r"\s*\{[^}]*overscroll-behavior:\s*contain")
        self.assertRegex(css, r"dialog::backdrop\s*\{[^}]*overflow:\s*hidden")
        self.assertIn("@starting-style", css)
        self.assertIn("prefers-reduced-motion", css)
        self.assertNotIn("style.cssText", js)
        proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", "ui", "--help"],
                              capture_output=True, check=True, env=dict(PYTHON_ENV, PYTHONPROFILEIMPORTTIME="1"))
        self.assertIn(b"memcore.ui.server", proc.stderr)
        self.assertNotRegex(proc.stderr, rb"\|\s*(numpy|onnxruntime|tokenizers)\b")


class Loopback(Wire, Vault):
    def setUp(self):
        super().setUp()
        self.server = UIServer(self.app)
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 3)
        self.addCleanup(self.app.stopping.set)

    def send(self, method, path, headers, data):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(method, path, data, headers)
        return conn.getresponse()

    def test_shutdown(self):
        self.login()
        self.request("/api/shutdown")
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def test_real_cli_idle_exit(self):
        cmd = [sys.executable, "-B", "-m", "memcore.cli", "ui", "--vault", str(self.v.root),
               "--no-open", "--no-daemon", "--idle-minutes", "0.005"]
        proc = subprocess.run(cmd, capture_output=True, timeout=10, check=True,
                              env=dict(PYTHON_ENV, PYTHONPROFILEIMPORTTIME="1"))
        self.assertTrue(proc.stdout.startswith(b"http://127.0.0.1:") and b"/#token=" in proc.stdout)
        self.assertNotRegex(proc.stderr, rb"\|\s*(numpy|onnxruntime|tokenizers)\b")


class GitIntegration(GitVaultFixture, unittest.TestCase):
    def post(self, endpoint, **kw):
        status, data = self.app.dispatch("/api/" + endpoint, kw)
        self.assertEqual(status, 200, data)
        return data

    def judge(self, operation):
        page = self.post("profile")
        return self.post("proposals/" + operation, proposal_id=page["proposals"][0]["proposal_id"],
                         expected_profile_sha256=page["profile_sha256"], **({"section": 1} if operation == "approve" else {}))

    def exercise(self, push):
        base = self.configure("enabled=true\nauto_push=" + str(push).lower())
        self.app = UIApp(Settings(self.v, False))

        def check(result):
            self.assertTrue(result["git"]["committed"])
            self.assertEqual(result["git"]["pushed"], push)
            self.assertEqual(self.git("status", "--porcelain"), "")
            run = self.nightly(hourly_check=True, now_dt=datetime.now().astimezone() + timedelta(days=2))
            self.assertTrue(run["ok"], run)
            self.assertEqual(run["status"], "noop")
            self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD") if push else base)

        check(self.judge("approve"))
        check(self.judge("reject"))
        digest = self.post("forget/preview", mem_id="m1")["impact_digest"]
        tx = self.post("forget", mem_id="m1", expected_impact_digest=digest)
        check(tx)
        check(self.post("undo", tx_id=tx["tx_id"]))

    def test_local_only(self):
        self.exercise(False)

    def test_auto_push(self):
        self.exercise(True)

    def test_retry(self):
        self.configure("enabled=true\nauto_push=true")
        self.app = UIApp(Settings(self.v, False))
        self.git("remote", "set-url", "origin", str(self.root.parent / "missing.git"))
        failed = self.judge("approve")["git"]
        self.assertEqual(failed["state"], "persisted_unbacked")
        self.assertTrue(failed["retryable"])
        self.git("remote", "set-url", "origin", str(self.remote))
        self.assertTrue(self.post("git/retry")["git"]["pushed"])
        self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD"))
