"""M1 Hook Contract, Connection Budget, Zero Heavy Deps, Doctor & Code Hygiene Tests (H2 & H4)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from test_layout import PYTHON_ENV, HOME_PATH, source_directory

REPO_ROOT = Path(__file__).resolve().parents[2]

from memcore.config import VaultPaths, now_shanghai_str
from memcore.doctor import check_client_mismatch, check_hook_errors, check_recall_logs
from memcore.doctor_codex import check_codex_hooks_trust
from memcore.hooks.cli import extract_workspace_context, handle_hook_event
from memcore.retrieval.recall_core import run_session_hook_recall
from memcore.retrieval.tokenizer import (
    PERSONAL_HINT_WORDS,
    has_personal_signal,
    is_worker_or_subagent,
)
from memcore.storage.index_db import sync_index_db
from memcore.storage.runtime_db import open_runtime_db


class M1HookAndDoctorTests(unittest.TestCase):
    def test_single_turn_sqlite_connect_budget_at_most_two(self) -> None:
        """H2: Active hook turn triggers <= 2 sqlite3.connect calls (1 runtime + 1 index ro)."""
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            (paths.observations_dir / "2026-12-18.md").write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n"
                "1. **园区能源创新赛备选方案。** 讨论光伏热斑推理、低碳诊断 APP 与教学楼控能仿真方案。\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)

            real_connect = sqlite3.connect
            calls: list[str] = []

            def _counting_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
                calls.append(str(args[0]) if args else "")
                return real_connect(*args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("sqlite3.connect", side_effect=_counting_connect):
                out = run_session_hook_recall(
                    conversation_id="claude:budget-1",
                    raw_user_input="园区能源创新赛的光伏热斑和教学楼控能仿真方案",
                    use_daemon=False,
                    profile_dir=paths.root,
                )
            self.assertIn("园区能源创新赛备选方案", out)
            self.assertLessEqual(len(calls), 2, f"Expected <=2 connects, got {len(calls)}: {calls}")

            # Skipped turn must open at most 1 connection (runtime.sqlite only)
            calls.clear()
            with mock.patch("sqlite3.connect", side_effect=_counting_connect):
                out_skip = run_session_hook_recall(
                    conversation_id="claude:budget-1",
                    raw_user_input="好的",
                    use_daemon=False,
                    profile_dir=paths.root,
                )
            self.assertEqual(out_skip, "")
            self.assertLessEqual(len(calls), 1, f"Skipped turn expected <=1 connect, got {len(calls)}")

    def test_hooks_cli_imports_zero_heavy_dependencies(self) -> None:
        """H2: Importing memcore.hooks.cli must NEVER load numpy/onnxruntime/tokenizers."""
        env = PYTHON_ENV
        code = (
            "import json, sys; "
            "import memcore.hooks.cli; "
            "import memcore.retrieval.recall_core; "
            "bad = [m for m in ('numpy', 'onnxruntime', 'tokenizers') if m in sys.modules]; "
            "print(json.dumps({'bad': bad}))"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data["bad"], [], f"Heavy ML modules leaked into hook import chain: {data['bad']}")

    def test_main_session_agent_type_not_skipped_and_subagent_skipped(self) -> None:
        """H4: Main session with agent_type MUST NOT be skipped; subagent with agent_id MUST skip."""
        main_payload = {"agent_type": "architect", "cwd": "/tmp/proj", "session_id": "main-01"}
        self.assertFalse(is_worker_or_subagent("我上次怎么定的矩阵库规范", env={}, hook_payload=main_payload))

        ctx = extract_workspace_context("claude", main_payload, env={})
        self.assertEqual(ctx.client, "claude")
        self.assertEqual(ctx.cwd, "/tmp/proj")
        self.assertEqual(ctx.workspace_paths, ("/tmp/proj",))
        self.assertEqual(ctx.conversation_key, "claude:main-01")

        # Subagent & sidechain strictly skipped
        self.assertTrue(is_worker_or_subagent("普通提问", env={}, hook_payload={"agent_id": "sub-1"}))
        self.assertTrue(is_worker_or_subagent("普通提问", env={}, hook_payload={"isSidechain": True}))
        self.assertTrue(is_worker_or_subagent("普通提问", env={"CLAUDE_JOB_DIR": "/tmp/job"}, hook_payload={}))
        self.assertTrue(is_worker_or_subagent("普通提问", env={"PERSONAL_MEMORY_SKIP": "1"}, hook_payload={}))

        # Fabricated dead Orca env vars must NOT cause skips
        self.assertFalse(
            is_worker_or_subagent(
                "我之前定过什么代码规范",
                env={"ORCA_DISPATCH_ID": "d1", "ORCA_WORKER_ID": "w1", "ORCA_PANE_KEY": "p1"},
                hook_payload={},
            )
        )

    def test_antigravity_workspace_context_never_falls_back_to_process_cwd(self) -> None:
        agy_ctx = extract_workspace_context(
            "antigravity",
            {"workspacePaths": ["/tmp/ws_a/", "/tmp/ws_b"], "cwd": "/tmp/ws_b/", "conversationId": "c99"},
            env={"PWD": "/tmp/plugin_dir"},
        )
        self.assertEqual(agy_ctx.client, "antigravity")
        self.assertEqual(agy_ctx.cwd, "/tmp/ws_a")
        self.assertEqual(agy_ctx.workspace_paths, ("/tmp/ws_a", "/tmp/ws_b"))
        self.assertEqual(agy_ctx.conversation_key, "agy:c99")

        empty_agy = extract_workspace_context("antigravity", {}, env={"PWD": "/tmp/plugin_dir"})
        self.assertEqual(empty_agy.cwd, "")
        self.assertEqual(empty_agy.workspace_paths, ())

    def test_three_client_hook_output_schemas(self) -> None:
        """P0: Antigravity uses protojson injectSteps; Claude/Codex use hookSpecificOutput."""
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.profile_md.write_text("# PROFILE\n\n## 1 身份\n- 测试画像\n", encoding="utf-8")
            (paths.observations_dir / "2026-12-18.md").write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n"
                "1. **园区能源创新赛备选方案。** 讨论光伏热斑推理与教学楼控能仿真方案。 → 倾向轻量化落地｜推断\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)

            # Antigravity SessionStart (hit & empty)
            agy_ss = handle_hook_event("antigravity", "SessionStart", "{}", vault_dir=paths.root, use_daemon=False)
            self.assertIn("injectSteps", agy_ss)
            self.assertNotIn("hookSpecificOutput", agy_ss)
            self.assertIn("测试画像", agy_ss["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Antigravity PreInvocation (hit, empty skip, invalid json fail-open)
            agy_pre_hit = handle_hook_event(
                "antigravity",
                "PreInvocation",
                json.dumps({"invocationNum": 0, "conversationId": "c1", "lastUserInput": "园区能源创新赛光伏热斑教学楼控能仿真方案"}),
                vault_dir=paths.root,
                use_daemon=False,
            )
            self.assertEqual(agy_pre_hit["terminationBehavior"], "")
            self.assertEqual(len(agy_pre_hit["injectSteps"]), 1)
            msg = agy_pre_hit["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("园区能源创新赛备选方案", msg)
            self.assertIn("→ 倾向轻量化落地｜推断", msg)

            agy_pre_empty = handle_hook_event(
                "antigravity",
                "PreInvocation",
                json.dumps({"invocationNum": 1, "lastUserInput": "好的"}),
                vault_dir=paths.root,
                use_daemon=False,
            )
            self.assertEqual(agy_pre_empty, {"injectSteps": [], "terminationBehavior": ""})

            agy_pre_err = handle_hook_event("antigravity", "PreInvocation", "{bad-json", vault_dir=paths.root, use_daemon=False)
            self.assertEqual(agy_pre_err, {"injectSteps": [], "terminationBehavior": ""})

            # Claude & Codex UserPromptSubmit + SessionStart
            for cli_name in ("claude", "codex"):
                ss = handle_hook_event(cli_name, "SessionStart", "{}", vault_dir=paths.root, use_daemon=False)
                self.assertEqual(ss["hookSpecificOutput"]["hookEventName"], "SessionStart")
                self.assertNotIn("injectSteps", ss)
                up = handle_hook_event(
                    cli_name,
                    "UserPromptSubmit",
                    json.dumps({"session_id": f"{cli_name}-s1", "prompt": "园区能源创新赛光伏热斑教学楼控能仿真方案"}),
                    vault_dir=paths.root,
                    use_daemon=False,
                )
                self.assertEqual(up["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
                self.assertIn("园区能源创新赛备选方案", up["hookSpecificOutput"]["additionalContext"])
                up_empty = handle_hook_event(cli_name, "UserPromptSubmit", json.dumps({"prompt": "好的"}), vault_dir=paths.root, use_daemon=False)
                self.assertEqual(up_empty, {})

    def test_generic_word_geren_removed_from_personal_hint_words(self) -> None:
        self.assertNotIn("个人", PERSONAL_HINT_WORDS)
        self.assertFalse(has_personal_signal("个人所得税专项附加扣除怎么计算"))
        self.assertFalse(has_personal_signal("个人博客 CSS 响应式布局技巧"))

    def test_hook_errors_fail_open_and_never_persist_raw_user_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.index_dir.mkdir(parents=True, exist_ok=True)
            secret_text = "SUPER_SECRET_USER_PROMPT_987654321"

            # 1. Malformed JSON stdin -> fail open + hook_errors recorded without raw input
            out1 = handle_hook_event("codex", "UserPromptSubmit", f"{{bad json {secret_text}", vault_dir=paths.root)
            self.assertEqual(out1, {})

            # 2. Missing prompt field -> fail open + MissingField recorded
            out2 = handle_hook_event(
                "claude",
                "UserPromptSubmit",
                json.dumps({"session_id": "s1", "cwd": "/tmp/x"}),
                vault_dir=paths.root,
            )
            self.assertEqual(out2, {})

            conn = open_runtime_db(paths.runtime_db)
            try:
                rows = conn.execute("SELECT client, error_type, missing_fields, detail FROM hook_errors").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0][1], "JSONDecodeError")
                self.assertEqual(rows[1][1], "MissingField")
                self.assertEqual(rows[1][2], "prompt")
                for row in rows:
                    self.assertNotIn(secret_text, " ".join(str(x) for x in row))
            finally:
                conn.close()

            st, msg = check_hook_errors(paths)
            self.assertEqual(st, "WARN")
            self.assertIn("7d_errors=2", msg)

    def test_doctor_client_mismatch_codex_trust_and_p95_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            rt = open_runtime_db(paths.runtime_db)
            try:
                now_s = now_shanghai_str()
                rt.execute(
                    "INSERT INTO cursors VALUES ('codex:s1', 'codex', '', 1.0, 10, 5, ?)",
                    (now_s,),
                )
                rt.execute(
                    "INSERT INTO cursors VALUES ('agy:s1', 'antigravity', '', 1.0, 10, 5, ?)",
                    (now_s,),
                )
                rt.execute(
                    "INSERT INTO hook_dedup(conversation_id, turn_seq, last_input_hash, updated_at) VALUES ('agy:s1', 1, 'h', strftime('%s','now'))"
                )
                for ms in (12.0, 18.0, 22.0, 150.0):
                    rt.execute(
                        "INSERT INTO recall_logs(ts, client, mode, elapsed_ms, hit_count) VALUES (?, 'antigravity', 'hybrid', ?, 1)",
                        (now_s, ms),
                    )
                rt.commit()
            finally:
                rt.close()

            st_mis, msg_mis = check_client_mismatch(paths)
            self.assertEqual(st_mis, "WARN")
            self.assertIn("codex", msg_mis)

            st_rl, msg_rl = check_recall_logs(paths, p95_warn_ms=100.0)
            self.assertEqual(st_rl, "WARN")
            self.assertIn("p95=", msg_rl)

            # Sandbox Codex config.toml trust & dual-memory conflict diagnosis
            codex_dir = Path(tmp) / "codex_home"
            codex_dir.mkdir()
            hooks_file = codex_dir / "hooks.json"
            hooks_file.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "SessionStart": [
                                {"hooks": [{"command": "orca"}, {"command": "python bin/agent_hook.py --client codex"}]}
                            ],
                            "UserPromptSubmit": [
                                {"hooks": [{"command": "orca"}, {"command": "python bin/agent_hook.py --client codex"}]}
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg_file = codex_dir / "config.toml"
            hook_key = json.dumps(f"{hooks_file}:session_start:0:0")
            cfg_file.write_text(
                '[features]\nmemories = true\n\n'
                '[memories]\nuse_memories = true\n\n'
                f'[hooks.state.{hook_key}]\nenabled = true\n',
                encoding="utf-8",
            )
            st_cx, msg_cx = check_codex_hooks_trust(codex_dir=codex_dir)
            self.assertEqual(st_cx, "WARN")
            self.assertIn("session_start:0:1", msg_cx)
            self.assertIn("user_prompt_submit:0:1", msg_cx)
            self.assertIn("dual-memory conflict", msg_cx)

            # Authorize both :0:1 hooks and disable native memories -> PASS
            hk1 = json.dumps(f"{hooks_file}:session_start:0:1")
            hk2 = json.dumps(f"{hooks_file}:user_prompt_submit:0:1")
            cfg_file.write_text(
                '[features]\nmemories = false\n\n'
                '[memories]\nuse_memories = false\ngenerate_memories = false\n\n'
                f'[hooks.state.{hk1}]\nenabled = true\n\n'
                f'[hooks.state.{hk2}]\nenabled = true\n',
                encoding="utf-8",
            )
            st_cx2, msg_cx2 = check_codex_hooks_trust(codex_dir=codex_dir)
            self.assertEqual(st_cx2, "PASS", msg_cx2)

    def test_code_hygiene_line_limit_and_zero_hardcoded_user_paths(self) -> None:
        """H4: Every src/memcore/*.py & tests/unit/*.py strictly < 350 lines; 0 hardcoded personal paths."""
        memcore_dir = source_directory(REPO_ROOT)
        py_files = sorted(memcore_dir.rglob("*.py"))
        unit_files = sorted((REPO_ROOT / "tests" / "unit").rglob("*.py"))
        self.assertGreater(len(py_files), 10)
        for p in (*py_files, *unit_files):
            line_cnt = len(p.read_text(encoding="utf-8").splitlines())
            self.assertLess(line_cnt, 350, f"{p.name} has {line_cnt} lines (>= 350)")

        forbidden_pat = HOME_PATH
        test_files = [p for p in sorted((REPO_ROOT / "tests").rglob("*")) if p.is_file() and "__pycache__" not in p.parts]
        scan_targets = [*py_files, *test_files]
        if (REPO_ROOT / "pyproject.toml").is_file():
            scan_targets.append(REPO_ROOT / "pyproject.toml")
        for p in scan_targets:
            content = p.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(
                forbidden_pat.search(content),
                f"Hardcoded personal path found in {p.name}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
