"""MCP wire contract, vault privacy boundaries and local-only Git integration."""
from datetime import datetime, timedelta
from contextlib import redirect_stderr
import io
import json
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import memcore
from memcore.config import VaultPaths
from memcore.hooks.cli import handle_hook_event
from memcore.mcp import protocol, views
from memcore.mcp.server import Server, Settings, parse_settings
from memcore.search_uncertainty import assess_search_uncertainty
from memcore.storage.index_db import sync_index_db
from test_layout import PYTHON_ENV
from test_m5b_tx_git import GitVaultFixture

MARK = "藏词x859"
QUERY = "我之前的园区能源创新赛光伏热斑和教学楼控能仿真方案"
TOOL_NAMES = {"memory_" + s for s in ("search", "timeline", "profile", "working", "propose", "forget")}


def request(method, rid=1, **params):
    msg = dict(jsonrpc="2.0", method=method, params=params)
    if rid is not None:
        msg["id"] = rid
    return protocol.encode(msg)


def framed(body):
    return f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n".encode() + body


def serve(server, data):
    stream = io.BytesIO()
    server.serve(io.BytesIO(data), stream)
    return stream.getvalue()


def rpc(server, method, **params):
    return json.loads(serve(server, request(method, **params) + b"\n"))


def tool(server, name, *, error=None, **args):
    result = rpc(server, "tools/call", name="memory_" + name, arguments=args)["result"]
    data = result["structuredContent"]
    if (result["isError"] != bool(error) or (error and data["code"] != error)
            or json.loads(result["content"][0]["text"]) != data):
        raise AssertionError(result)
    return data


def resource(server, key):
    return rpc(server, "resources/read", uri="memcore://" + key)["result"]["contents"][0]


class MCP(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.v.profile_md.write_text("## 1 画像\n核心\n## 8 协议\n内部规则\n## 9 提案\n- [ ] 待审 | 证据 | 依据 | 风险\n", encoding="utf-8")
        self.v.working_md.write_text("热状态\n", encoding="utf-8")
        self.doc = self.v.observations_dir / "2030-01-01.md"
        self.doc.write_text("## 今日样本\n1. **园区能源创新赛备选方案。** 光伏热斑和教学楼控能仿真方案。"
                            + MARK + " → 推断 <!-- mem:id=m1 ent=kv -->\n", encoding="utf-8")
        self.argv = ["--vault", str(self.v.root), "--no-daemon"]
        self.server = Server(parse_settings(self.argv))
        self.writer = Server(parse_settings(self.argv + ["--allow-forget"]))

    def test_stdio_session(self):
        notices = [request(m, None) for m in ("notifications/initialized", "notifications/cancelled", "unknown")]
        notices.append(request("tools/call", None, name="memory_propose", arguments=dict(content="x", evidence="y")))
        before = self.v.profile_md.read_bytes()
        self.assertEqual(serve(self.server, b"\n".join(notices) + b"\n"), b"")
        self.assertEqual(before, self.v.profile_md.read_bytes())
        session = [request("initialize", 0, protocolVersion="2025-11-25", clientInfo={}, capabilities={}),
                   *notices, request("ping", "a"), request("tools/list", 2), request("resources/list", 3),
                   request("resources/read", 4, uri="memcore://profile")]
        replies = list(map(json.loads, serve(self.server, b"\n".join(session) + b"\n").splitlines()))
        self.assertEqual([r["id"] for r in replies], [0, "a", 2, 3, 4])
        init, pong, tools, resources, profile = [r["result"] for r in replies]
        self.assertEqual(init, dict(protocolVersion="2025-11-25", capabilities={"tools": {}, "resources": {}},
                                    serverInfo=dict(name="memcore", version=memcore.__version__)))
        self.assertEqual(pong, {})
        self.assertCountEqual([t["name"] for t in tools["tools"]], TOOL_NAMES)
        self.assertCountEqual([r["uri"] for r in resources["resources"]], ["memcore://profile", "memcore://working"])
        self.assertEqual(profile["contents"], [dict(uri="memcore://profile", mimeType="text/markdown", text="## 1 画像\n核心")])
        for version in ("2025-06-18", "2025-03-26", "2024-11-05", "other"):
            reply = rpc(self.server, "initialize", protocolVersion=version)
            self.assertEqual(reply["result"]["protocolVersion"], version if version != "other" else "2025-11-25")

    def test_content_length(self):
        body = request("resources/read", "编号", uri="memcore://working")
        raw = serve(self.server, framed(request("notifications/initialized", None)) + framed(body))
        header, payload = raw.split(b"\r\n\r\n")
        self.assertEqual(header, f"Content-Length: {len(payload)}".encode())
        self.assertEqual(json.loads(payload)["result"]["contents"][0]["text"], "热状态\n")

    def test_errors_and_recovery(self):
        for body, code in [(b"{", -32700), (b"\xff", -32700), (b"{}", -32600), (b"[]", -32600),
                           (request("absent"), -32601), (request("tools/call", name="absent"), -32602),
                           (request("resources/read", uri="file:///unknown"), -32602)]:
            self.assertEqual(json.loads(serve(self.server, body + b"\n"))["error"]["code"], code)
        for name, args in [("search", {}), ("search", dict(query="x", top_k=True)), ("timeline", dict(query=" ")),
                           ("forget", dict(mem_id="m1", confirm="false")), ("forget", dict(mem_id="m1", hard=True))]:
            self.assertEqual(rpc(self.writer, "tools/call", name="memory_" + name, arguments=args)["error"]["code"], -32602)
        ping = request("ping")
        boundary = ping.ljust(1_048_576)
        for wrap in (framed, lambda b: b + b"\n"):
            replies = list(protocol.frames(io.BytesIO(serve(self.server, wrap(boundary) + wrap(boundary + b" ") + wrap(ping)))))
            first, oversized, last = [json.loads(frame[1]) for frame in replies]
            self.assertEqual(first["result"], {})
            self.assertEqual(oversized["error"]["code"], -32600)
            self.assertEqual(last, first)

    def test_real_cli_clean_stdio_and_imports(self):
        payload = b"\n".join([request("initialize"), request("notifications/initialized", None),
                              request("tools/call", 2, name="memory_search", arguments=dict(query=QUERY)),
                              request("tools/call", 3, name="memory_propose", arguments=dict(content="新", evidence="证据")),
                              request("ping", 4)]) + b"\n"
        proc = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", "mcp", *self.argv],
                              env=dict(PYTHON_ENV, PYTHONPROFILEIMPORTTIME="1"), input=payload,
                              capture_output=True, check=True, timeout=30)
        replies = list(map(json.loads, proc.stdout.splitlines()))
        self.assertEqual([item["id"] for item in replies], [1, 2, 3, 4])
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertEqual(replies[1]["result"]["structuredContent"],
                         {"hits": [], "uncertain": False, "uncertainty_reason": ""})
        self.assertEqual(replies[2]["result"]["structuredContent"]["added"], 1)
        self.assertIn(b"memcore.mcp.server", proc.stderr)
        self.assertNotRegex(proc.stderr, rb"\|\s*(numpy|onnxruntime|tokenizers|socketserver)\b")

    def test_warning_uses_only_verified_page(self):
        self.doc.write_text("## 今日样本\n1. Atlas v2.40 <!-- mem:id=a -->\n"
                            "2. Atlas v2.4 canary <!-- mem:id=b -->\n", encoding="utf-8")
        raw = dict(hits=[dict(mem_id=mid, evidence_tier="anchor", raw_bm25_norm=1) for mid in "ab"],
                   mode="bm25_fallback", trace=dict(policy="private"))
        with patch.object(views, "retrieve_v4", return_value=raw) as retrieve:
            first = tool(self.server, "search", query="Atlas v2.4", top_k=1)
            retrieve.assert_called_once()
            self.assertEqual(set(first), {"hits", "uncertain", "uncertainty_reason"})
            self.assertTrue(first["uncertain"])
            self.assertEqual(first["uncertainty_reason"], "unmatched_identifier")
            both = tool(self.server, "search", query="Atlas v2.4", top_k=3, include_trace=True)
            self.assertEqual([h["mem_id"] for h in both["hits"]], ["a", "b"])
            self.assertEqual((both["uncertain"], both["uncertainty_reason"]), (False, ""))
            self.assertEqual(both["trace"], {"mode": "bm25_fallback"})
            self.doc.write_text(self.doc.read_text(encoding="utf-8").replace(
                "id=b", "id=b status=retracted at=2030-01-02"), encoding="utf-8")
            after = tool(self.server, "search", query="Atlas v2.4", top_k=3)
            self.assertEqual(after, first)
            for key in ("canary", "evidence_tier", "raw_bm25_norm", "private"):
                self.assertNotIn(key, str(after))

    def test_weak_warning_without_public_trace(self):
        hit = dict(mem_id="m1", evidence_tier="anchor")
        raw = dict(hits=[hit])
        with patch.object(views, "retrieve_v4", return_value=raw):
            for trace in (False, True):
                data = tool(self.server, "search", query="unrelated words", include_trace=trace)
                self.assertEqual((data["uncertain"], data["uncertainty_reason"]), (True, "weak_grounding"))
            raw.update(trace=None, query_tokens=["光伏"], policy_ctx=SimpleNamespace(query_entities=()))
            self.assertFalse(tool(self.server, "search", query="unrelated words")["uncertain"])
            raw.update(query_tokens=["unrelated"], policy_ctx=SimpleNamespace(query_entities=("kv",)))
            self.assertFalse(tool(self.server, "search", query="unrelated words")["uncertain"])

    def test_identifiers_require_one_row_and_preserve_boundaries(self):
        hits = [dict(fact="BX-170 12号"), dict(fact="BX-170-A 2号")]
        self.assertEqual(assess_search_uncertainty("BX-170 2号", hits), (True, "unmatched_identifier"))
        hits.append(dict(fact="BX 170 2号"))
        self.assertEqual(assess_search_uncertainty("BX-170 2号", hits), (False, ""))

    def test_policy_precedence_and_closed_failure(self):
        before = sorted(self.v.root.rglob("*"))
        tool(self.server, "forget", error="forget_disabled_by_policy", mem_id="m1", confirm=True)
        self.assertEqual(sorted(self.v.root.rglob("*")), before)
        self.assertNotIn("retracted", self.doc.read_text(encoding="utf-8"))
        tool(self.writer, "forget", mem_id="missing", error="not_found")
        flags = ["--allow-forget", "--allow-retracted-history"]
        for config, enabled in [("true", True), ("false", False)]:
            self.v.config_toml.write_text(f"[mcp]\nallow_forget={config}\nallow_retracted_history={config}\n", encoding="utf-8")
            for options, expected in [([], enabled), (flags, True), ([f.replace("--", "--no-") for f in flags], False)]:
                s = parse_settings(self.argv + options)
                self.assertEqual((s.allow_forget, s.allow_retracted_history), (expected, expected))
                tool(Server(s), "forget", mem_id="m1", error=None if expected else "forget_disabled_by_policy")
        for malformed in ("[mcp", '[mcp]\nallow_forget="true"\nallow_retracted_history=true'):
            self.v.config_toml.write_text(malformed, encoding="utf-8")
            self.assertEqual(parse_settings(self.argv + flags), Settings(self.v, False))

    def test_proposal_privacy_all_fields(self):
        original = self.v.profile_md.read_bytes()
        values = dict(content="提案", evidence="证据", rationale="依据", risk="风险")
        for key in values:
            for token in ("#私密", "别记这轮", "不要记这轮"):
                tool(self.server, "propose", error="private_content_rejected", **{**values, key: "前缀 " + token})
                self.assertEqual(self.v.profile_md.read_bytes(), original)
        synthetic = "sk-" + "a" * 32
        result = tool(self.server, "propose", **{k: f"{v} {synthetic} t@example.invalid" for k, v in values.items()})
        self.assertEqual(result["added"], 1)
        self.assertNotIn(synthetic, self.v.profile_md.read_text(encoding="utf-8"))
        row = tool(self.server, "profile")["proposals"][-1]
        for k in values:
            self.assertEqual(row[k], values[k] + " [REDACTED_API_KEY] [REDACTED_EMAIL]")

    def test_stale_index_and_chain(self):
        sync_index_db(self.v, use_daemon=False)
        active = self.doc.read_text(encoding="utf-8")
        hit, = tool(self.server, "search", query=QUERY)["hits"]
        self.assertEqual(set(hit), {"mem_id", "doc_date", "doc_path", "memory_type", "status", "title",
                                    "fact", "entity_ids", "vec_sim", "fused", "bm25_norm"})
        self.assertEqual(hit["doc_path"], "observations/" + self.doc.name)
        for st in ("retracted", "superseded"):
            self.doc.write_text(active.replace("ent=kv", f"ent=kv status={st} by=m2 at=2030-01-02"), encoding="utf-8")
            # MCP asks for explicit retrieval. Its raw index candidates must still exercise
            # projection-time redaction, even though the default Hook already rejects them.
            raw = views.retrieve_v4(QUERY, profile_dir=self.v.root, use_daemon=False, retrieval_mode="explicit")
            self.assertTrue(raw["hits"])
            self.assertEqual([item["mem_id"] for item in raw["hits"]], ["m1"])
            self.assertEqual(views.retrieve_v4(QUERY, profile_dir=self.v.root, use_daemon=False)["hits"], [])
            data = tool(self.server, "search", query=QUERY, include_trace=True)
            self.assertEqual(data["hits"], [])
            self.assertNotIn("m1", str(data))
        (self.v.observations_dir / "2030-01-02.md").write_text("## 今日样本\n1. 替代 <!-- mem:id=m2 ent=kv -->", encoding="utf-8")
        history = tool(self.server, "timeline", entity="kv")
        self.assertEqual(history["downstream"], {"m1": ["m2"]})
        self.assertEqual(history["upstream"], {"m2": ["m1"]})
        self.assertEqual(history["items"][1]["superseded_at"], "2030-01-02")
        self.assertEqual(len(tool(self.server, "timeline", entity="kv", limit=0)["items"]), 1)
        with patch.object(views, "retrieve_v4", return_value={"hits": []}) as retrieve:
            tool(self.server, "search", query="x", cwd="project", top_k=99)
            retrieve.assert_called_once_with("x", profile_dir=self.v.root, workspace_paths=["project"], top_k=10,
                                             use_daemon=False, retrieval_mode="explicit")

    def test_retraction_all_surfaces(self):
        (self.v.state_dir / "rejected_proposals.json").write_text('{"rejected":["已拒绝"]}', encoding="utf-8")
        (self.v.state_dir / "working.json").write_text(json.dumps(dict(items=[
            dict(item_id="w", topic="活跃", summary=MARK), dict(item_id="z", topic=MARK, status="resolved")])), encoding="utf-8")
        self.v.config_toml.write_text("[mcp]\nallow_retracted_history=true\n", encoding="utf-8")
        sync_index_db(self.v, use_daemon=False)
        self.assertIn(MARK, str(tool(self.server, "search", query=QUERY)))
        preview = tool(self.writer, "forget", mem_id="m1")
        self.assertIn("target", preview)
        self.assertNotIn("retracted", self.doc.read_text(encoding="utf-8"))
        outcome = tool(self.writer, "forget", mem_id="m1", confirm=True, reason="不返回理由",
                       expected_impact_digest=preview["impact_digest"])
        self.assertTrue(outcome["tx_id"])
        self.assertIn(MARK, self.doc.read_text(encoding="utf-8"))
        self.assertEqual(tool(self.server, "search", query=QUERY)["hits"], [])
        row, = tool(self.server, "timeline", mem_id="m1")["items"]
        self.assertEqual(set(row), {"mem_id", "doc_date", "status", "retracted_at", "body_redacted"})
        self.assertTrue(row["retracted_at"] and row["body_redacted"])
        self.assertEqual(row["status"], "retracted")
        for k in ("include_retracted_body", "allow_retracted_history"):
            reply = rpc(self.server, "tools/call", name="memory_timeline", arguments={"mem_id": "m1", k: True})
            self.assertEqual(reply["error"]["code"], -32602)
            self.assertNotIn(MARK, str(reply))
        self.assertEqual(tool(self.server, "timeline", query=MARK)["items"], [])
        self.assertEqual(tool(self.server, "timeline", entity="kv")["items"], [])
        trusted = tool(Server(parse_settings(self.argv)), "timeline", query=MARK)
        self.assertIn(MARK, trusted["items"][0]["fact"])
        self.assertNotIn("不返回理由", str(trusted))
        profile = tool(self.server, "profile")
        self.assertEqual(profile["pending_count"], 1)
        self.assertEqual(set(profile["proposals"][0]), {"proposal_id", "index", "content", "evidence", "rationale", "risk"})
        self.assertEqual(profile["proposals"][0]["content"], "待审")
        self.assertNotIn("proposals", tool(self.server, "profile", include_proposals=False))
        working = tool(self.server, "working")
        self.assertEqual(set(working["items"][0]), {"item_id", "section", "topic", "status", "entity_ids", "updated_at"})
        self.assertEqual(len(working["items"]), 1)
        start = handle_hook_event("codex", "SessionStart", "{}", vault_dir=self.v.root, use_daemon=False, env={})
        self.assertIn("核心", str(start))
        for key, view in (("profile", profile), ("working", working)):
            text = resource(self.server, key)["text"]
            self.assertEqual(text, view["text"])
            self.assertNotIn("待审", text)
            for hidden in (MARK, "内部规则", "已拒绝"):
                self.assertNotIn(hidden, str((text, view, start)))

    def test_legacy_annotation_cannot_override_retraction(self):
        self.doc.write_text(self.doc.read_text(encoding="utf-8").strip() + " <!-- superseded: 2020-01-01 -->\n", encoding="utf-8")
        self.assertEqual(tool(self.server, "timeline", query=MARK)["items"][0]["status"], "superseded")
        tool(self.writer, "forget", mem_id="m1", confirm=True)
        self.assertEqual(tool(self.server, "timeline", query=MARK)["items"], [])
        row, = tool(self.server, "timeline", mem_id="m1")["items"]
        self.assertEqual(row["status"], "retracted")
        self.assertNotIn(MARK, str(row))

    def test_diagnostics_off_wire(self):
        def broken(*args):
            print("diagnostic")
            raise OSError(MARK)

        buf = io.StringIO()
        with redirect_stderr(buf), patch.object(views, "resource", side_effect=broken):
            response = rpc(self.server, "resources/read", uri="memcore://working")
        self.assertEqual(response["id"], 1)
        self.assertEqual(response["error"]["code"], -32603)
        self.assertIn("diagnostic", buf.getvalue())
        self.assertNotIn(MARK, str(response) + buf.getvalue())


class WriteIntegration(GitVaultFixture, unittest.TestCase):
    def exercise(self, push):
        base = self.configure("enabled=true\nauto_push=" + str(push).lower())
        server = Server(Settings(self.v, use_daemon=False, allow_forget=True))

        def check(write):
            self.assertTrue(write["git"]["committed"])
            self.assertEqual(write["git"]["pushed"], push)
            self.assertEqual(self.git("status", "--porcelain"), "")
            run = self.nightly(hourly_check=True, now_dt=datetime.now().astimezone() + timedelta(days=2))
            self.assertTrue(run["ok"], run)
            self.assertEqual(run["status"], "noop")
            self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD") if push else base)

        digest = tool(server, "forget", mem_id="m1")["impact_digest"]
        check(tool(server, "propose", content="新提案", evidence="m1"))
        before = self.git("rev-parse", "HEAD"), self.doc.read_bytes()
        tool(server, "forget", error="forget_impact_stale", mem_id="m1", confirm=True, expected_impact_digest=digest)
        self.assertEqual((self.git("rev-parse", "HEAD"), self.doc.read_bytes()), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.v.state_dir / "undo_log.jsonl").exists())
        fresh = tool(server, "forget", mem_id="m1")["impact_digest"]
        check(tool(server, "forget", mem_id="m1", confirm=True, expected_impact_digest=fresh))

    def test_local_only(self):
        self.exercise(False)

    def test_push_to_temporary_bare_repo(self):
        self.exercise(True)
