"""Regression tests for P1-1 small-vault lexical recall, P1-2 lexical doctor, and P2-3 uncertainty."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from memcore import cli
from memcore.config import VaultPaths
from memcore.doctor import check_sqlite_index
from memcore.ops.remember import remember_memory
from memcore.retrieval.pipeline import retrieve_v4
from memcore.ui.views_ui import detect_client_configs, sanitize_doctor_checks, search_with_diagnostics


class LexicalColdStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = VaultPaths.from_dir(self.tmp.name)
        self.paths.observations_dir.mkdir(parents=True)
        self.paths.state_dir.mkdir(parents=True)

    def test_single_memory_cold_start_and_adversarial_controls(self):
        remember_memory(
            self.paths,
            "AtlasDB v2.4 WAL truncation on CedarLine-XM100 and XM9981; what is the plan for 日常喝美式咖啡不加糖",
            title="AtlasDB v2.4",
            use_daemon=False,
            sync_git=False,
        )
        for q in (
            "AtlasDB", "WAL", "AtlasDB WAL", "v2.4", "CedarLine-XM100", "XM9981",
            "咖啡", "美式", "不加糖", "what is AtlasDB?", "请问 咖啡",
        ):
            res = search_with_diagnostics(self.paths, q, mode="explicit", use_daemon=False)
            self.assertEqual(len(res["hits"]), 1, f"expected hit for {q!r}: {res}")
            self.assertFalse(res["uncertain"], f"unexpected uncertainty for {q!r}: {res}")
            self.assertNotIn("confidence", res)

        # Pure stopwords (including contiguous CJK phrases & English stopwords present in doc),
        # wrong versions, adjacent IDs, and off-topic must return 0 hits.
        for neg in (
            "what is the", "do you have", "如何 哪个 请问", "有没有", "请问一下", "我们之前",
            "v2.5", "v2.40", "XM101", "XM998", "CedarLine-XM101", "Why do stars twinkle?",
        ):
            res = search_with_diagnostics(self.paths, neg, mode="explicit", use_daemon=False)
            self.assertEqual(res["hits"], [], f"expected 0 hits for {neg!r}: {res}")

        # Mixed stopwords + 1/3 informative word must not bypass lexical anchor threshold via stopword BM25 mass.
        with tempfile.TemporaryDirectory() as td2:
            p2 = VaultPaths.from_dir(td2)
            p2.observations_dir.mkdir(parents=True)
            p2.state_dir.mkdir(parents=True)
            remember_memory(p2, "what is the plan for vacation; 有没有空位; 请问一下时间; 我们之前讨论; 相关资料在这里和那里", title="misc", use_daemon=False, sync_git=False)
            for q in ("what is the AtlasDB WAL plan", "有没有", "请问一下", "我们之前", "相关", "这里", "那里"):
                res = search_with_diagnostics(p2, q, mode="explicit", use_daemon=False)
                self.assertEqual(res["hits"], [], f"unexpected lexical bypass for {q!r}: {res}")

        # Valid Chinese compound words containing stopword substrings must NOT be broken.
        for word, fact in (("相关性", "相关性分析报告"), ("现在时", "英语一般现在时用法"), ("请问茶", "请问茶水间位置")):
            with tempfile.TemporaryDirectory() as td3:
                p3 = VaultPaths.from_dir(td3)
                p3.observations_dir.mkdir(parents=True)
                p3.state_dir.mkdir(parents=True)
                remember_memory(p3, fact, title=word, use_daemon=False, sync_git=False)
                res = search_with_diagnostics(p3, word, mode="explicit", use_daemon=False)
                self.assertEqual(len(res["hits"]), 1, f"missed valid CJK word {word!r}")

        # Related product + wrong version flags uncertainty without claiming high confidence.
        wrong_ver = search_with_diagnostics(self.paths, "AtlasDB v2.5", mode="explicit", use_daemon=False)
        self.assertEqual(len(wrong_ver["hits"]), 1)
        self.assertTrue(wrong_ver["uncertain"])
        self.assertEqual(wrong_ver["uncertainty_reason"], "unmatched_identifier")

    def test_five_memory_small_vault_and_hook_invariance(self):
        rows = [
            ("AtlasDB WAL", "All write transactions in AtlasDB must truncate WAL after commit."),
            ("CLI output", "NovaCLI defaults to human-readable bilingual output while preserving --json."),
            ("Benchmark style", "Prefer concise conclusion-first engineering reports with commands."),
            ("咖啡偏好", "日常喝美式不加糖，下午四点后不喝咖啡。"),
            ("架构决策", "本地存储采用纯文本 Markdown 作为唯一事实源。"),
        ]
        for title, fact in rows:
            remember_memory(self.paths, fact, title=title, use_daemon=False, sync_git=False)

        for q in ("AtlasDB", "WAL", "AtlasDB WAL", "Markdown", "json", "咖啡", "美式", "不加糖"):
            res = retrieve_v4(q, profile_dir=self.paths.root, top_k=10, use_daemon=False, retrieval_mode="explicit")
            self.assertGreaterEqual(len(res["hits"]), 1, f"explicit missed {q!r}")

        # Hook auto-injection must NOT be relaxed for generic/short queries.
        for q in ("AtlasDB", "WAL", "Markdown", "what is the", "Why do stars twinkle?"):
            res = retrieve_v4(q, profile_dir=self.paths.root, top_k=3, use_daemon=False, retrieval_mode="hook")
            self.assertEqual(res["hits"], [], f"hook unexpectedly admitted {q!r}")


class UncertaintyBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = VaultPaths.from_dir(self.tmp.name)
        self.paths.observations_dir.mkdir(parents=True)
        self.paths.state_dir.mkdir(parents=True)
        remember_memory(self.paths, "AtlasDB release v2.40 ships with node XM9981", title="AtlasDB XM9981", use_daemon=False, sync_git=False)
        remember_memory(self.paths, "AtlasDB patch v2.4.1 deployed on XM998-A and ABC-XM998", title="AtlasDB v2.4.1", use_daemon=False, sync_git=False)
        remember_memory(self.paths, "雪松港务 1100站夜班通道开放", title="雪松港务1100站", use_daemon=False, sync_git=False)
        remember_memory(self.paths, "HarborLine-AB77 carrier schedule on Monday", title="HarborLine-AB77", use_daemon=False, sync_git=False)

    def test_full_boundary_identifier_checks(self):
        cases = [
            ("AtlasDB XM998", True, "unmatched_identifier"),
            ("AtlasDB v2.4", True, "unmatched_identifier"),
            ("雪松港务 100站", True, "unmatched_identifier"),
            ("CedarLine-AB77 carrier", True, "unmatched_identifier"),
            ("AtlasDB XM9981", False, ""),
            ("AtlasDB v2.40", False, ""),
            ("AtlasDB v2.4.1", False, ""),
            ("AtlasDB XM998-A", False, ""),
            ("雪松港务 1100站", False, ""),
            ("HarborLine-AB77", False, ""),
        ]
        for q, exp_uncertain, exp_reason in cases:
            res = search_with_diagnostics(self.paths, q, mode="explicit", use_daemon=False)
            self.assertGreaterEqual(len(res["hits"]), 1, f"expected candidate for {q!r}")
            self.assertEqual(res["uncertain"], exp_uncertain, f"wrong uncertain for {q!r}: {res}")
            self.assertEqual(res["uncertainty_reason"], exp_reason, f"wrong reason for {q!r}: {res}")
            self.assertNotIn("confidence", res)


class DoctorLexicalAndClientsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "vault"
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()

    def test_doctor_distinguishes_lexical_partial_and_corrupt(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["init", "--vault", str(self.root), "--non-interactive", "--json"]), 0)
        paths = VaultPaths.from_dir(self.root)
        # Empty lexical vault also emits mode=lexical.
        st_empty, det_empty = check_sqlite_index(paths, use_daemon=False)
        self.assertEqual(st_empty, "PASS")
        self.assertIn("mode=lexical", det_empty)
        remember_memory(paths, "AtlasDB lexical cold-start note", title="AtlasDB", use_daemon=False, sync_git=False)

        # Pure lexical mode: PASS (exit 0), NOT FAIL.
        st_lex, det_lex = check_sqlite_index(paths, use_daemon=False)
        self.assertEqual(st_lex, "PASS")
        self.assertIn("mode=lexical", det_lex)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["doctor", "--vault", str(self.root), "--no-daemon", "--codex-dir", str(self.home / ".codex")])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("[PASS] sqlite-index", buf.getvalue())

        sanitized = sanitize_doctor_checks([("sqlite-index", st_lex, det_lex)])
        self.assertEqual(sanitized[0]["code"], "index_lexical_ok")
        self.assertEqual(sanitized[0]["hint_key"], "hint_index_lexical_ok")
        self.assertEqual(sanitized[0]["metrics"].get("mode"), "lexical")

        # Semantic enabled on same unembedded vault: still FAIL.
        st_sem, _ = check_sqlite_index(paths, use_daemon=True)
        self.assertEqual(st_sem, "FAIL")

        # Local model installed + --no-daemon: WARN (partial_lexical), not FAIL.
        paths.embed_model_dir.mkdir(parents=True, exist_ok=True)
        (paths.embed_model_dir / "model_quantized.onnx").write_bytes(b"fake")
        (paths.embed_model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
        st_part, det_part = check_sqlite_index(paths, use_daemon=False)
        self.assertEqual(st_part, "WARN")
        self.assertIn("mode=partial_lexical", det_part)
        self.assertEqual(sanitize_doctor_checks([("sqlite-index", st_part, det_part)])[0]["code"], "index_partial_unembedded")

        # Corrupted vector bytes (including zero-dim empty blob & non-integer float dim=1.5): ALWAYS FAIL.
        for dim_val, blob_sql in ((2, "zeroblob(7)"), (0, "zeroblob(0)"), (1.5, "zeroblob(6)")):
            with closing(sqlite3.connect(paths.index_db)) as conn:
                conn.execute(f"UPDATE chunks SET dim=?, vec={blob_sql} WHERE status='active'", (dim_val,))
                conn.commit()
            for ud in (False, True):
                st_bad, det_bad = check_sqlite_index(paths, use_daemon=ud)
                self.assertEqual(st_bad, "FAIL")
                self.assertIn("corrupt_vec=1", det_bad)
            self.assertEqual(sanitize_doctor_checks([("sqlite-index", st_bad, det_bad)])[0]["code"], "index_corrupt_vec")

        # Legacy DB with corrupted vector bytes or float dim must also FAIL regardless of --no-daemon.
        for ldim, lblob in ((2, b"1234567"), (1.5, b"\x00" * 6)):
            with tempfile.TemporaryDirectory() as td_leg:
                lp = VaultPaths.from_dir(td_leg)
                lp.observations_dir.mkdir(parents=True)
                lp.index_dir.mkdir(parents=True)
                with closing(sqlite3.connect(lp.legacy_db)) as conn:
                    conn.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, dim INTEGER, vec BLOB)")
                    conn.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, tokens)")
                    conn.execute("INSERT INTO chunks VALUES ('c1', ?, ?)", (ldim, lblob))
                    conn.execute("INSERT INTO chunks_fts VALUES ('c1', 'alpha')")
                    conn.commit()
                self.assertEqual(check_sqlite_index(lp, use_daemon=False)[0], "FAIL")
                self.assertEqual(check_sqlite_index(lp, use_daemon=True)[0], "FAIL")

    def test_detect_client_configs_requires_real_vault_bound_hooks(self):
        paths = VaultPaths.from_dir(self.root)
        paths.root.mkdir(parents=True)
        claude_cfg = self.home / ".claude" / "settings.json"
        claude_cfg.parent.mkdir(parents=True)
        # Generic Claude settings file without MemCore hooks must NOT show connected.
        claude_cfg.write_text(json.dumps({"theme": "dark", "hooks": {"SessionStart": [{"command": "echo hi"}]}}), encoding="utf-8")
        self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "not_connected")

        # Only one of two required events bound to this vault -> partial.
        cmd_start = f"python3 -I -B -m memcore.cli hook --client claude --event SessionStart --vault {paths.root}"
        cmd_prompt = f"python3 -I -B -m memcore.cli hook --client claude --event UserPromptSubmit --vault {paths.root}"
        claude_cfg.write_text(json.dumps({"hooks": {"SessionStart": [{"command": cmd_start}]}}), encoding="utf-8")
        self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "partial")

        # Both events bound to this vault -> connected.
        claude_cfg.write_text(
            json.dumps({"hooks": {"SessionStart": [{"command": cmd_start}], "UserPromptSubmit": [{"command": cmd_prompt}]}}),
            encoding="utf-8",
        )
        self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "connected")

        # Duplicate, abbreviated (--va=/other, --v /other), or --help flags must be rejected.
        for bad_pair in (
            (f"memcore hook --client claude --event SessionStart --vault {paths.root} --vault=/other",
             f"memcore hook --client claude --event UserPromptSubmit --vault {paths.root} --vault=/other"),
            (f"memcore hook --client claude --event SessionStart --vault={paths.root} --va=/other",
             f"memcore hook --client claude --event UserPromptSubmit --vault={paths.root} --va=/other"),
            (f"memcore hook --client claude --event SessionStart --vault {paths.root} --v /other",
             f"memcore hook --client claude --event UserPromptSubmit --vault {paths.root} --v /other"),
            (f"memcore hook --client claude --event SessionStart --vault {paths.root} --help",
             f"memcore hook --client claude --event UserPromptSubmit --vault {paths.root} --help"),
        ):
            claude_cfg.write_text(
                json.dumps({"secret": {"apiKey": "do-not-decode"}, "hooks": {
                    "SessionStart": [{"command": bad_pair[0]}], "UserPromptSubmit": [{"command": bad_pair[1]}]
                }}),
                encoding="utf-8",
            )
            self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "not_connected")

        # Malformed JSON (invalid array, trailing comma, non-ASCII digit) must report partial, not connected.
        eq_start = f"memcore hook --client claude --event SessionStart --vault={paths.root}"
        eq_prompt = f"memcore hook --client claude --event UserPromptSubmit --vault={paths.root}"
        hooks_json = json.dumps({"SessionStart": [{"command": eq_start}], "UserPromptSubmit": [{"command": eq_prompt}]})
        for broken in (
            '{"broken": [xxx], "hooks": ' + hooks_json + "}",
            '{"hooks": ' + hooks_json + ",}",
            '{"broken": [1\uff12], "hooks": ' + hooks_json + "}",
        ):
            claude_cfg.write_text(broken, encoding="utf-8")
            self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "partial")

        # Single --vault=PATH equals syntax is valid and connects cleanly.
        claude_cfg.write_text(
            json.dumps({"hooks": {"SessionStart": [{"command": eq_start}], "UserPromptSubmit": [{"command": eq_prompt}]}}),
            encoding="utf-8",
        )
        self.assertEqual(detect_client_configs(paths, home_dir=self.home)["claude"], "connected")

        # Hooks bound to a different vault -> not_connected.
        other_vault = Path(self.tmp.name) / "other"
        other_vault.mkdir()
        self.assertEqual(detect_client_configs(VaultPaths.from_dir(other_vault), home_dir=self.home)["claude"], "not_connected")

    def test_sanitize_hook_sources_metrics_and_hints(self):
        from importlib.resources import files

        cases = [
            ("PASS", "mismatch=0 source_span=0 cache_only=0 missing_active=0 invalid=0",
             "ok", "", {"mismatch": 0, "source_span": 0, "cache_only": 0, "missing_active": 0, "invalid": 0}),
            ("WARN", "mismatch=2 source_span=1 cache_only=3 missing_active=4 invalid=5. /secret/path leaked",
             "hook_sources_drift", "hint_hook_sources",
             {"mismatch": 2, "source_span": 1, "cache_only": 3, "missing_active": 4, "invalid": 5}),
            ("WARN", "No split index for automatic source verification. Check sqlite-index.",
             "hook_sources_no_split", "hint_hook_sources_no_split", {}),
            ("WARN", "Cannot verify sources. Check links, encoding and index schema.",
             "hook_sources_unreadable", "hint_hook_sources_unreadable", {}),
        ]
        for status, detail, exp_code, exp_hint, exp_metrics in cases:
            out = sanitize_doctor_checks([("hook-sources", status, detail)])[0]
            self.assertEqual(out["code"], exp_code)
            self.assertEqual(out["hint_key"], exp_hint)
            self.assertEqual(out["metrics"], exp_metrics)
            self.assertNotIn("secret", str(out))

        app_js = files("memcore.ui").joinpath("static").joinpath("app.js").read_text(encoding="utf-8")
        for key in ("hint_hook_sources", "hint_hook_sources_no_split", "hint_hook_sources_unreadable"):
            self.assertIn(key, app_js)


if __name__ == "__main__":
    unittest.main()
