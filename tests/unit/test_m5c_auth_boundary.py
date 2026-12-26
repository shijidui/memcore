"""Synthetic sessions only. Never touch the caller's clients or external credentials."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import patch

from test_layout import compress_zstd

from memcore.collectors.models import filter_and_format_turns, message_time
from memcore.config import VaultPaths
from memcore.ops import nightly
from memcore.ops.ingest_policy import resolve_ingest_policy, resolve_llm_policy
from memcore.providers.llm import OpenAICompatibleProvider, ScriptedLLMProvider

DAY = "2026-01-02"
BEFORE = DAY + "T00:00:00.499Z"
START = DAY + "T00:00:00.500Z"
TS = datetime.fromisoformat(START).timestamp()
NEW = "NEW_MARKER 决定使用蓝色 AFTER_MARKER"
SCANS = dict(agy="scan_antigravity", claude="scan_claude", codex="scan_codex",
             dsh="scan_dsh", gemini="scan_gemini_takeout")
EMPTY = '{"memory_candidates":[],"working_ops":[]}'


def session(root, source):
    path = root / "--demo" / "test" / "session.v4.jsonl.zstd"
    path.parent.mkdir(parents=True, exist_ok=True)
    turns = [
        (START, "assistant", "ORPHAN_MARKER"),
        (BEFORE, "user", "BEFORE_MARKER"),
        (START, "assistant", "CROSS_MARKER"),
        (BEFORE, "user", "#私密 PRIVATE_MARKER"),
        (START, "assistant", "ANSWER_MARKER"),
        (None, "user", "MISSING_MARKER"),
        (START, "assistant", "MISSING_REPLY_MARKER"),
        ("bad", "user", "BAD_MARKER"),
        (START, "assistant", "BAD_REPLY_MARKER"),
        (START, "user", NEW),
        (None, "assistant", "UNDATED_MARKER"),
        (START, "assistant", "VISIBLE_REPLY"),
    ]
    rows = []
    for ts, role, text in turns:
        user = role == "user"
        if source == "agy":
            rec = dict(type="USER_INPUT" if user else "PLANNER_RESPONSE",
                       source="USER_EXPLICIT" if user else "MODEL", created_at=ts, content=text)
        elif source == "claude":
            rec = dict(type=role, timestamp=ts, message=dict(content=text))
        elif source == "codex":
            rec = dict(type="response_item", timestamp=ts, payload=dict(type="message", role=role, content=text))
        elif source == "dsh":
            data = dict(source=dict(kind="user"), content=text) if user else dict(message=dict(content=text))
            stamp = {BEFORE: int(TS * 1000) - 1, START: TS * 1000}.get(ts, ts)
            rec = dict(type=role + "/message", time=stamp, data=data)
        else:
            if not user:
                continue  # Takeout stores prompt and reply as one timed record.
            reply = "VISIBLE_REPLY" if text == NEW else "ANSWER_MARKER"
            rec = dict(time=ts, title="Prompted " + text, safeHtmlItem=[dict(html=reply)])
            if ts == BEFORE:
                rec["subtitles"] = [dict(name="BEFORE_MARKER was used in this chat")]
        rows.append(rec)

    if source == "gemini":
        rows.append(dict(time=BEFORE, title="Created Gemini Canvas titled BEFORE_MARKER"))
        path.write_text(json.dumps(rows), encoding="utf-8")
        options = dict(gemini_path=str(path))
    else:
        raw = "\n".join(map(json.dumps, rows)).encode()
        if source == "dsh":
            raw = compress_zstd(raw)
            if raw is None:
                raise unittest.SkipTest("zstd unavailable")
            options = dict(dsh_sessions_dir=root)
        else:
            options = {source + "_glob": str(path)}
            if source == "codex":
                options["imports_path"] = root / "absent"
        path.write_bytes(raw)
    os.utime(path, (TS + 10, TS + 10))
    params = dict(gemini_path=options.get("gemini_path", ""), source_overrides=options, since_days=0,
                  sources=source, no_commit=True, use_daemon=False)
    return path, options, params


def config(v, text):
    v.state_dir.mkdir(exist_ok=True)
    v.config_toml.write_text(text, encoding="utf-8")


class BoundaryTests(unittest.TestCase):
    def test_five_sources_collector_request_and_disk(self):
        for source, name in SCANS.items():
            with self.subTest(source=source), tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                path, kwargs, params = session(v.root, source)
                config(v, f'[ingest]\nenabled=true\nsources=["{source}"]\nstart_after="{START}"')
                scan = getattr(nightly, name)
                batch, = scan(since_ts=0, cursors={}, start_after_ts=TS, **kwargs)
                self.assertEqual([t[2] for t in batch.turns], [NEW, "VISIBLE_REPLY"])
                self.assertNotIn("BEFORE_MARKER", batch.formatted_text)
                self.assertIn(NEW, batch.formatted_text)
                fact = dict(section="sample", event_date=DAY, memory_type="project_decision",
                            title="配色方案", fact=NEW, source_id=batch.source_key,
                            evidence_spans=[dict(turn_idx=0, quote=NEW)])
                provider = ScriptedLLMProvider([json.dumps(dict(memory_candidates=[fact], working_ops=[])),
                                                '{"verdict":"ENTAILED"}'])
                result = nightly.run_nightly(v.root, provider=provider, **params)
                self.assertTrue(result["ok"], result)
                doc = (v.observations_dir / (DAY + ".md")).read_text(encoding="utf-8")
                self.assertIn(NEW, doc)
                self.assertIn(NEW, provider.calls[0][-1]["content"])
                self.assertIn("VISIBLE_REPLY", provider.calls[0][-1]["content"])
                for marker in ("BEFORE", "ANSWER", "ORPHAN", "PRIVATE", "CROSS", "MISSING", "BAD", "UNDATED"):
                    self.assertNotIn(marker + "_MARKER", doc + str(provider.calls))
                self.assertFalse(scan(since_ts=0, cursors=nightly._load_cursors_ro(v), start_after_ts=TS, **kwargs))
                late = scan(since_ts=0, cursors={}, start_after_ts=TS + 1, **kwargs)
                if source == "gemini":
                    self.assertEqual(late, [])
                else:
                    self.assertEqual(len(late), 1)
                    self.assertFalse(late[0].substantive or late[0].turns)
                os.utime(path, (TS - 2, TS - 2))
                self.assertFalse(scan(since_ts=0, cursors={}, start_after_ts=TS, **kwargs))

    def test_revoke_during_scan(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(nightly, "probe_endpoint_reachable",
                side_effect=AssertionError), patch.object(nightly, "OpenAICompatibleProvider", side_effect=AssertionError):
            v = VaultPaths.from_dir(tmp)
            _, _, params = session(v.root, "claude")
            config(v, '[ingest]\nenabled=true\n[llm]\nenabled=true\nbase_url="https://unit.invalid"\nmodel="x"')
            scan = nightly.scan_claude

            def revoke(*args, **kwargs):
                result = scan(*args, **kwargs)
                config(v, "[ingest]\nenabled=false")
                return result

            with patch.object(nightly, "scan_claude", side_effect=revoke):
                result = nightly.run_nightly(tmp, **params)
            self.assertEqual(result, dict(ok=False, status="authorization_changed", cursors_advanced=0))
            self.assertFalse(v.cursors_snapshot.exists() or v.runtime_db.exists())

    def test_bad_times_are_not_today(self):
        for value in (None, False, 123, {}, [], "yesterday", DAY, DAY + "Z", DAY + "X12:00:00Z", "9999-12-31T23:59:59Z"):
            self.assertIsNone(message_time(value)[1])
        for value in (None, True, "123", float("inf"), float("nan"), 10**400):
            self.assertIsNone(message_time(value, milliseconds=True)[1])

    def test_cursor_replay_respects_privacy_and_time(self):
        for prompt, stamp in [("#私密", TS), ("#私密", TS - 1), ("旧提问", TS - 1), ("无时间", None),
                              ("正常提问", TS)]:
            raw = [("", "user", prompt), ("", "assistant", "reply"), ("", "user", NEW)]
            turns, _, _, cursors = filter_and_format_turns(
                raw, "codex", "", [(0, 1), (0, 2), (0, 3)], 1, [stamp, TS, TS], TS)
            self.assertEqual([t[2] for t in turns], (["reply"] if prompt == "正常提问" else []) + [NEW])
            self.assertEqual(cursors[-1], (0, 3))
        self.assertFalse(filter_and_format_turns(raw, "codex", "", after_ts=TS)[0])

    def test_permissions_and_import_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            v = VaultPaths.from_dir(tmp)
            _, _, params = session(v.root, "claude")
            config(v, f'[ingest]\nenabled=true\nsources=["claude","agy"]\nstart_after="{START}"\n'
                      '[ingest.source_boundaries]\nclaude="2026-01-02T08:00:01+08:00"')
            p = resolve_ingest_policy(v)
            self.assertEqual(p.default_start_after_ts, TS)
            self.assertEqual(p.source_start_after_ts, {"claude": TS + .5})
            params.update(sources="claude,codex", dry_run=True)
            with patch.object(nightly, "scan_codex", side_effect=AssertionError), patch.object(
                    nightly, "scan_antigravity", side_effect=AssertionError):
                self.assertEqual(nightly.run_nightly(tmp, **params)["packed_batches"], 0)
            params["sources"] = "claude"
            config(v, '[ingest]\nenabled=false\nsources=[]\n[llm]\nenabled=false')
            params.update(ignore_ingest_disabled=True, start_after_override=TS + 1)
            self.assertEqual(nightly.run_nightly(tmp, **params)["packed_batches"], 0)
            result = nightly.run_nightly(tmp, source_boundaries_override={"claude": TS}, **params)
            self.assertEqual(result["packed_batches"], 1)
            config(v, "[broken")
            self.assertEqual(nightly.run_nightly(tmp, **params)["status"], "ingest_disabled")

    def test_no_implicit_access(self):
        invalid = ["[bad", 'ingest="x"', "llm=false", "[ingest]\nenabled=1", "[llm]\nenabled=0",
                   '[ingest]\nsources=["agy", 2]', '[ingest]\nstart_after="2026-01-02T00:00:00"',
                   '[ingest]\nstart_after="2026-01-02T00:00:00+08:60"',
                   '[ingest]\nstart_after="bad"', "[ingest]\nstart_after=123",
                   '[ingest.source_boundaries]\nclaude="bad"', '[ingest.source_boundaries]\nother="bad"',
                   "[llm]\napi_key_env=5", "[llm]\nmodel=[]", "[llm]\nkeychain_service=true"]
        off = ["[ingest]\nenabled=false\n[llm]\nenabled=false", "[ingest]\nenabled=true\nsources=[]"]
        missing = ["[llm]\nenabled=false", '[llm]\nenabled=true\nmodel="configured"',
                   '[llm]\nenabled=true\nbase_url="https://unit.invalid"']
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            v = VaultPaths.from_dir(tmp)
            _, _, params = session(v.root, "claude")
            keys = dict(MEMCORE_API_KEY="synthetic", DEEPSEEK_API_KEY="synthetic")
            stack.enter_context(patch.dict(os.environ, keys))
            get = type(os.environ).__getitem__

            def guard(env, key):
                self.assertNotIn(key, keys)
                return get(env, key)

            stack.enter_context(patch.object(type(os.environ), "__getitem__", guard))
            targets = ["memcore.ops.nightly." + n for n in (*SCANS.values(), "probe_endpoint_reachable",
                                                             "OpenAICompatibleProvider", "_load_cursors_ro")]
            targets += ["urllib.request.urlopen", "memcore.providers.llm.resolve_api_key",
                        "memcore.platform.keyring.resolve_api_key", "socket.create_connection"]
            guards = [stack.enter_context(patch(n, side_effect=AssertionError(n))) for n in targets]
            for text in invalid + off + missing:
                with self.subTest(text=text):
                    config(v, text)
                    if text in invalid:
                        self.assertFalse(resolve_ingest_policy(v).enabled)
                        self.assertFalse(resolve_llm_policy(v).enabled)
                        self.assertFalse(resolve_llm_policy(v).legacy_fallback)
                    result = nightly.run_nightly(tmp, **params)
                    if text in missing:
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["status"], "llm_not_configured")
                        self.assertEqual(result["cursors_advanced"], 0)
                    else:
                        self.assertEqual(result, dict(ok=True, status="ingest_disabled", scanned_sessions=0,
                                                      substantive_sessions=0, packed_batches=0))
                    self.assertFalse(v.cursors_snapshot.exists() or v.runtime_db.exists())
            for guard_mock in guards:
                guard_mock.assert_not_called()

    def test_explicit_provider_and_legacy(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "MEMCORE_API_BASE": "https://legacy.invalid", "MEMCORE_MODEL": "legacy",
        }), patch.object(nightly, "probe_endpoint_reachable", return_value=(True, "")) as probe, patch.object(
            nightly, "OpenAICompatibleProvider", return_value=ScriptedLLMProvider([EMPTY])) as factory:
            v = VaultPaths.from_dir(tmp)
            self.assertTrue(resolve_ingest_policy(v).enabled)
            self.assertIsNone(resolve_ingest_policy(v).sources)
            self.assertTrue(resolve_llm_policy(v).legacy_fallback)
            _, _, params = session(v.root, "claude")
            self.assertTrue(nightly.run_nightly(tmp, **params)["ok"])
            factory.assert_called_once_with(base_url="https://legacy.invalid", model="legacy")
            self.assertIn("BEFORE_MARKER", str(factory.return_value.calls))
            config(v, '[llm]\nenabled=true\nbase_url="https://unit.invalid"\nmodel="x"\n'
                      'api_key_env="TEST_KEY"\nkeychain_service="test-service"')
            self.assertEqual(nightly.build_nightly_parser().parse_args([]).model, "")
            _, _, params = session(v.root, "codex")
            factory.return_value = ScriptedLLMProvider([EMPTY])
            self.assertTrue(nightly.run_nightly(tmp, **params)["ok"])
            probe.assert_called_with("https://unit.invalid", timeout=2.0)
            factory.assert_called_with(base_url="https://unit.invalid", model="x", api_key_env="TEST_KEY",
                                       keychain_service="test-service", legacy_fallback=False)
            opts = resolve_llm_policy(v).provider_options("http://localhost:9000", "override")
            self.assertEqual((opts["base_url"], opts["model"]), ("http://localhost:9000", "override"))

    def test_explicit_credentials_no_legacy_fallback(self):
        with patch.dict(os.environ, {"TEST_KEY": "", "DEEPSEEK_API_KEY": "synthetic"}), patch(
                "memcore.providers.llm.resolve_api_key", return_value="") as lookup:
            provider = OpenAICompatibleProvider(nightly.DEFAULT_API_BASE, "x", api_key_env="TEST_KEY",
                                               keychain_service="test-service", legacy_fallback=False)
            self.assertFalse(provider.api_key)
            lookup.assert_called_once_with("", "test-service")

    def test_disabled_retry_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(nightly, "retry_pending_git_sync",
                return_value={"ok": True}) as retry, patch.object(nightly, "scan_claude", side_effect=AssertionError):
            v = VaultPaths.from_dir(tmp)
            (v.root / ".git").mkdir()
            config(v, "[ingest]\nenabled=false")
            v.index_dir.mkdir()
            nightly.pending_file(v).write_bytes(b"{}")
            for flags in (dict(dry_run=True), dict(sample_run=True), dict(no_commit=True)):
                self.assertEqual(nightly.run_nightly(tmp, sources="claude", **flags)["status"], "ingest_disabled")
            retry.assert_not_called()
            result = nightly.run_nightly(tmp, sources="claude", hourly_check=True)
            self.assertEqual(result["status"], "ingest_disabled")
            retry.assert_called_once_with(v)
