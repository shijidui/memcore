"""Check byte-based Codex hook limits independently of character limits."""

import tempfile
import unittest
from unittest import mock

from memcore.config import VaultPaths
from memcore.hooks.cli import handle_hook_event


class CodexBudgetTests(unittest.TestCase):
    def test_legacy_renderer_and_dual_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            def render(client="codex", **kw):
                return handle_hook_event(client, "SessionStart", "{}", vault_dir=paths.root,
                                         env={}, **kw)["hookSpecificOutput"]["additionalContext"]
            self.assertEqual(render(context_renderer=lambda root, n: "legacy"), "legacy")
            for char in ("中", "a", "🌳"):
                paths.profile_md.write_text("# PROFILE\n" + char * 12000)
                result = render()
                self.assertIn(char * 1000, result)
                self.assertIn("已截断", result)
                self.assertLessEqual(len(result), 5500)
                self.assertLessEqual(len(result.encode()), 9800)

    def test_codex_utf8_session_budget_preserves_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.profile_md.write_text("# PROFILE\n" + "中文资料\n" * 950, encoding="utf-8")
            paths.working_md.write_text("# WORKING\n" + "近期任务\n" * 400, encoding="utf-8")
            widget = mock.Mock()
            widget.validate_structured_hints.return_value = []
            widget.render_session_widget.return_value = "硬 DDL 2030-01-01"
            with mock.patch("memcore.state.context_renderer.load_adapters_checked", return_value=([widget], [])):
                def context(client: str) -> str:
                    result = handle_hook_event(client, "SessionStart", "{}", vault_dir=paths.root, env={})
                    return result["hookSpecificOutput"]["additionalContext"]

                codex = context("codex")
                self.assertLessEqual(len(codex.encode("utf-8")), 9800)
                self.assertLess(codex.index("硬 DDL 2030-01-01"), codex.index("# PROFILE"))
                self.assertIn("# WORKING", codex)
                self.assertIn("近期任务", codex)
                self.assertIn("中文资料", codex)
                self.assertTrue(codex.endswith("</personal_memory_context>"))
                self.assertGreater(len(context("claude").encode("utf-8")), 10000)
