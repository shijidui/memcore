"""Isolated plugin, entity attribution, recovery and undo scenarios."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from memcore import cli
from memcore.adapters import example_readonly, load_adapters_checked
from memcore.adapters.trust import approval_record
from memcore.config import VaultPaths
from memcore.hooks.cli import handle_hook_event
from memcore.ingest.extractor import MemoryCandidate
from memcore.ingest.reconciler import reconcile_candidates, prepare_reconcile_writes
from memcore.ops.forget_undo import forget_memory, undo_transaction
from memcore.ops.rebuild import rebuild_vault
from memcore.providers.llm import ScriptedLLMProvider
from memcore.retrieval.pipeline import retrieve_v4
from memcore.state.retag import retag_entities, rollback_retag
from memcore.storage.crash_protocol import FourStepCommitter, read_ssot_rev, reconcile_crash_state
from memcore.storage.index_db import sync_index_db, read_index_rev
from memcore.storage.locks import FileDriftError, VaultWriteLock
from test_layout import PACKAGE_PARENT
from test_wave_reconcile import adjudicate


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.v = VaultPaths.from_dir(self.root / "vault")
        self.v.state_dir.mkdir(parents=True)
        self.v.observations_dir.mkdir()

    def session(self):
        return handle_hook_event("codex", "SessionStart", "{}", self.v.root, env={})["hookSpecificOutput"]["additionalContext"]

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as buf:
            rc = cli.main([*args, "--vault", str(self.v.root), "--no-daemon"])
        return rc, json.loads(buf.getvalue())


class PluginTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.v.profile_md.write_text("# PROFILE\n\n## 1 范例\n- base-context\n")
        self.v.index_dir.mkdir()
        self.trust = self.v.index_dir / "trusted_adapters.json"
        self.source = self.root / "demo.py"
        self.marker = self.root / "executed"
        self.script = Path(example_readonly.__file__).read_text()
        self.source.write_text(self.script)
        self.cfg = '[adapters.example_readonly]\nenabled=true\nsnapshot_path="state/demo.json"\n'
        (self.v.state_dir / "demo.json").write_text('{"items":[{"title":"sample-item"}]}')

    def approve(self, entry="demo:ExampleReadonlyAdapter"):
        rec = approval_record("example_readonly", self.source, entry)
        self.trust.write_text(json.dumps({"example_readonly": rec}))
        from memcore.platform.fs_acl import restrict_private
        restrict_private(self.trust)

    def assert_denied(self, reason):
        self.assertEqual(load_adapters_checked(self.v), ([], [{"name": "example_readonly", "error": reason}]))
        context = self.session()
        self.assertIn("base-context", context)
        self.assertIn(reason, context)
        rc, result = self.invoke("rebuild")
        self.assertNotEqual(rc, 0)
        self.assertFalse(result["ok"])
        self.assertEqual(result["adapter_errors"][0]["error"], reason)
        self.assertFalse(self.marker.exists())

    def test_declaration_never_installs_code(self):
        self.assertEqual(load_adapters_checked(self.v), ([], []))
        self.source.write_text(f"from pathlib import Path\nPath({str(self.marker)!r}).touch()\n" + self.script)
        self.v.config_toml.write_text(self.cfg)
        self.assert_denied("not_approved")
        self.approve()
        self.v.config_toml.write_text(self.cfg + f'entry="{self.source.as_posix()}:ExampleReadonlyAdapter"\n')
        self.assert_denied("invalid_declaration")
        self.v.config_toml.write_text(self.cfg)
        self.trust.write_text(self.trust.read_text().replace("demo:", "wrong:"))
        self.assert_denied("entry_drift")
        self.approve()
        self.source.write_text(self.source.read_text() + "# changed")
        self.assert_denied("content_drift")
        self.source.unlink()
        self.assert_denied("source_missing")

    def test_failures_preserve_context_and_report_rebuild(self):
        self.v.config_toml.write_text(self.cfg)
        for source, reason in [
            ("raise RuntimeError('private payload')", "import_failed"),
            (self.script.replace("self._items = None", "raise RuntimeError"), "init_failed"),
        ]:
            self.source.write_text(source)
            self.approve()
            self.assert_denied(reason)
            self.assertNotIn("private payload", self.session())
        self.source.write_text(self.script)
        self.approve()
        (self.v.state_dir / "demo.json").unlink()
        ctx = self.session()
        for token in ("base-context", "widget_failed", "hints_failed"):
            self.assertIn(token, ctx)
        result = rebuild_vault(self.v, use_daemon=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["adapter_errors"][0]["error"], "restore_failed")
        self.source.write_text(self.script.replace('"restored": True', '"restored": False')
                               .replace('len(self.list_known_items())', '0'))
        self.approve()
        self.assertFalse(rebuild_vault(self.v, use_daemon=False)["ok"])

    def test_session_connection_budget_and_disabled_plugin(self):
        from memcore.storage.runtime_db import open_runtime_db
        with closing(open_runtime_db(self.v.runtime_db)):
            pass
        self.v.config_toml.write_text(self.cfg)
        self.approve()
        self.assertTrue(rebuild_vault(self.v, use_daemon=False)["ok"])
        with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertIn("sample-item", self.session())
            self.assertLessEqual(connect.call_count, 2)
        self.v.config_toml.write_text("[adapters.example_readonly]\nenabled=false\n")
        self.assertEqual(load_adapters_checked(self.v), ([], []))

    def test_trust_file_must_be_local(self):
        self.v.config_toml.write_text(self.cfg)
        self.approve()
        outside = self.root / "elsewhere.json"
        self.trust.rename(outside)
        try:
            self.trust.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:  # no symlink privilege
                raise
            with patch.object(Path, "is_symlink", lambda path: path == self.trust):
                self.assert_denied("unsafe_trust_path")
        else:
            self.assert_denied("unsafe_trust_path")
            self.trust.unlink()
        outside.rename(self.trust)
        subprocess.run(["git", "init", "-q", str(self.v.root)], check=True)
        subprocess.run(["git", "-C", str(self.v.root), "add", "-f", ".index/trusted_adapters.json"], check=True)
        self.assert_denied("nonlocal_trust_file")

    def test_approval_restore_and_lightweight_session(self):
        self.v.config_toml.write_text(self.cfg)
        for entry in ("demo:ExampleReadonlyAdapter", f"{self.source}:ExampleReadonlyAdapter"):
            self.approve(entry)
            adapters, errors = load_adapters_checked(self.v)
            self.assertFalse(errors)
            self.assertEqual(adapters[0].list_known_items(), [{"title": "sample-item"}])
            self.assertEqual(adapters[0].validate_structured_hints([{"title": "sample-item"}]), ["sample-item"])
            self.assertIn("sample-item", self.session())
            rc, result = self.invoke("rebuild")
            self.assertEqual(rc, 0)
            self.assertEqual(result["adapters"]["example_readonly"]["count"], 1)
            self.assertEqual(result["adapter_errors"], [])
        script = """import sys
from memcore import config
from memcore.adapters import load_adapters_checked
from memcore.state.context_renderer import build_context_text
paths = config.VaultPaths.from_dir(sys.argv[1])
assert 'sample-item' in build_context_text(paths.root)
assert not set(sys.modules).intersection(('numpy','onnxruntime','tokenizers'))
paths.config_toml.write_text('[[adapters]]\\nname="example_readonly"\\nenabled=false\\n')
assert load_adapters_checked(paths) == ([], [])
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.v.root)], check=True,
                       env={**os.environ, "PYTHONPATH": PACKAGE_PARENT})


class RetagTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.entities = self.v.state_dir / "entities.json"
        self.entities.write_text(json.dumps({"entities": [
            dict(entity_id="ent_aa", aliases=["AlphaTiles"]),
            dict(entity_id="ent_bb", aliases=["BetaTiles"], anchors=["TileBatch"]),
        ]}))
        self.one = self.v.observations_dir / "2026-12-01.md"
        self.two = self.one.with_name("2026-12-02.md")
        self.one.write_bytes(('## 今日样本\r\n\r\n1. **格式。** AlphaTiles 采用文本。  '
                              '<!-- mem:id=20261201-111111 type=fact extra="ent=unknown" -->\r\n'
                              '2. **批次。** TileBatch 配置。 <!-- mem:id=20261201-222222 type=fact -->').encode())
        self.multi = "AlphaTiles 与 BetaTiles 默认保存为 PDF 格式文件。"
        self.two.write_text(f'## 今日样本\n1. **报告保存格式** {self.multi} '
                            '<!-- mem:id=20261202-333333 ent="ent_aa" type=project_decision custom=42 -->\n')
        sync_index_db(self.v, use_daemon=False)

    def apply(self, expand=False, **kw):
        plan = retag_entities(self.v, include_expansions=expand)
        return retag_entities(self.v, apply=True, use_daemon=False, plan_digest=plan["plan_digest"],
                              include_expansions=expand, **kw)

    def check_index(self, expected):
        with closing(sqlite3.connect(self.v.index_db)) as db:
            meta = dict(db.execute("SELECT key,value FROM meta"))
            self.assertEqual(int(meta["index_rev"]), read_index_rev(self.v.index_rev_file))
            self.assertEqual(int(meta["ssot_rev"]), read_ssot_rev(self.v))
            self.assertEqual(dict(db.execute("SELECT mem_id,entity_ids FROM chunks")), expected)
            links = {(mid, e) for mid, ids in expected.items() for e in ids.split(",") if e}
            self.assertEqual(set(db.execute("SELECT mem_id,entity_id FROM memory_links")), links)

    def test_preview_default_commit_and_inverse_with_append(self):
        original = self.one.read_bytes()
        second = self.two.read_bytes()
        rc, plan = self.invoke("migrate", "--retag-entities")
        self.assertEqual(rc, 0)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["plan_digest"], retag_entities(self.v)["plan_digest"])
        self.assertEqual(len(plan["empty_fills"]), 2)
        self.assertEqual(len(plan["scope_expansions"]), 1)
        self.assertEqual(plan["empty_fills"][1]["evidence"][0]["kind"], "anchor")
        self.assertEqual(plan["scope_expansions"][0]["new_entities"], ["ent_aa", "ent_bb"])
        self.assertFalse((self.v.state_dir / "working.json").exists())
        self.assertEqual(self.one.read_bytes(), original)
        for args in [[], ["--plan-digest", "a"*64], ["--plan-digest", plan["plan_digest"], "--include-expansions"]]:
            self.assertNotEqual(self.invoke("migrate", "--retag-entities", "--apply", *args)[0], 0)
            self.assertEqual(self.one.read_bytes(), original)
            self.assertEqual(read_ssot_rev(self.v), 0)
        before = read_index_rev(self.v.index_rev_file)
        with patch.object(VaultWriteLock, "acquire", autospec=True, side_effect=VaultWriteLock.acquire) as lock:
            result = self.apply()
            self.assertEqual(lock.call_count, 1)
        self.assertEqual(self.two.read_bytes(), second)
        self.assertEqual(self.one.read_bytes(), original.replace(b'unknown" -->', b'unknown" ent=ent_aa -->')
                         .replace(b"222222 type=fact -->", b"222222 type=fact ent=ent_bb -->"))
        self.assertGreater(read_index_rev(self.v.index_rev_file), before)
        self.assertEqual(read_ssot_rev(self.v), 1)
        self.check_index({"20261201-111111": "ent_aa", "20261201-222222": "ent_bb", "20261202-333333": "ent_aa"})
        self.assertFalse(self.apply()["retag_diff"])
        self.assertEqual(read_ssot_rev(self.v), 1)
        suffix = b"\n3. Later observation. <!-- mem:id=20261201-444444 type=fact -->\n"
        self.one.write_bytes(self.one.read_bytes() + suffix)
        rollback_retag(self.v, result["retag_diff"], use_daemon=False)
        self.assertEqual(self.one.read_bytes(), original + suffix)
        self.check_index({"20261201-111111": "", "20261201-222222": "", "20261202-333333": "ent_aa",
                          "20261201-444444": ""})

    def test_undo_protected(self):
        forgotten = forget_memory(self.v, "20261201-111111", use_daemon=False)
        preview = retag_entities(self.v)
        result = self.apply(True)
        for data in (preview, result):
            self.assertEqual(data["skipped_undo_protected"], 1)
            self.assertNotIn("20261201-111111", [d["mem_id"] for d in data["retag_diff"]])
        self.assertTrue(undo_transaction(self.v, forgotten["tx_id"], use_daemon=False)["ok"])
        self.assertEqual(retag_entities(self.v)["skipped_undo_protected"], 0)

    def test_concurrent_and_substituted_writes(self):
        original = self.one.read_bytes()
        commit = FourStepCommitter.commit
        plan = retag_entities(self.v)
        extra = self.one.with_name("added.md")
        for drift in ("writes", "member", "append"):
            def changed(committer, **kw):
                if drift == "writes":
                    kw["ssot_writes"] = {self.one: "wrong"}
                elif drift == "member":
                    extra.write_text("new")
                else:
                    self.two.write_text(self.two.read_text() + "added\n")
                return commit(committer, **kw)
            with patch.object(FourStepCommitter, "commit", changed), self.assertRaises(
                    ValueError if drift == "writes" else FileDriftError):
                retag_entities(self.v, apply=True, plan_digest=plan["plan_digest"], use_daemon=False)
            self.assertEqual(self.one.read_bytes(), original)
            extra.unlink(missing_ok=True)
        self.assertTrue(self.two.read_text().endswith("added\n"))

    def test_recover_partial_files(self):
        def interrupt(step):
            if step == "after_ssot_file_0":
                raise RuntimeError("fault")
        with self.assertRaisesRegex(RuntimeError, "fault"):
            self.apply(True, fault_injector=interrupt)
        self.assertTrue(reconcile_crash_state(self.v, use_daemon=False)["reconciled"])
        self.assertFalse(self.apply(True)["retag_diff"])
        self.check_index({"20261201-111111": "ent_aa", "20261201-222222": "ent_bb",
                          "20261202-333333": "ent_aa,ent_bb"})

    def test_multi_project_restatement_and_correction(self):
        def decide(scope, fact):
            c = MemoryCandidate("sample", "agy:test", "agy:test@L1-L1", "2026-12-10",
                                "project_decision", "报告保存格式", fact, entity_ids=scope)
            return reconcile_candidates([c], self.v, ScriptedLLMProvider(handler=adjudicate))[0][0]

        def ask_b():
            return [h["mem_id"] for h in retrieve_v4("BetaTiles 报告保存格式", self.v.root, use_daemon=False)["hits"]]
        changed = "AlphaTiles 默认保存为 HTML 格式文件。"
        for _ in range(2):
            self.assertEqual(decide(["ent_aa"], self.multi).action, "NOOP")
            self.assertEqual(decide(["ent_aa", "ent_bb"], self.multi).action, "ADD")
            self.assertEqual(decide(["ent_aa"], changed).action, "SUPERSEDE")
            self.assertNotIn("20261202-333333", ask_b())
            self.apply()
        self.apply(True)
        self.assertEqual(decide(["ent_aa", "ent_bb"], self.multi).action, "NOOP")
        self.assertEqual(decide(["ent_aa"], self.multi).action, "ADD")
        decision = decide(["ent_aa"], changed)
        self.assertEqual(decision.action, "ADD")
        writes, _ = prepare_reconcile_writes([decision], self.v)
        FourStepCommitter(self.v, use_daemon=False).commit(ssot_writes=writes)
        self.assertIn("20261202-333333", ask_b())
        self.assertNotIn(decision.new_mem_id, ask_b())


if __name__ == "__main__":
    unittest.main()
