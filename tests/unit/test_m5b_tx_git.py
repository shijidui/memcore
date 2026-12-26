"""Real Git repositories, local bare upstreams and deterministic crash boundaries."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.ops import git_snapshot, tx_git
from memcore.ops.forget_undo import forget_memory, inspect_forget_impact, undo_transaction
from memcore.ops.git_sync import check_dirty_managed_tree, git_sync_vault
from memcore.ops.nightly import run_nightly
from memcore.ops.status import set_sync_pending, sync_pending
from memcore.ops.tx_git import ConflictError, pending_file, retry_pending_git_sync
from memcore.providers.llm import ScriptedLLMProvider
from memcore.state.profile_ctl import (
    append_proposal, approve_proposal, list_proposals, parse_proposals, profile_version_sha256, reject_proposal,
)
from memcore.storage import batch
from memcore.storage.crash_protocol import reconcile_crash_state
from memcore.storage.locks import FileDriftError
from test_wave2_ingest import STAMP, response


class GitVaultFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root, self.remote = base / "vault", base / "upstream.git"
        self.root.mkdir()
        self.v = VaultPaths.from_dir(self.root)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.doc = self.v.observations_dir / "2030-01-01.md"
        self.doc.write_bytes("## 今日样本\r\n1. 存储引擎 <!-- mem:id=m1 ent=kv src=agy:x@L1-L5 -->\r\n".encode())
        self.v.profile_md.write_bytes("## 1 基本\n## 9 提案\n- [ ] A | 一\n- [ ] B | 二\n".encode())
        (self.root / ".gitignore").write_bytes(b".index/\n")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("add", ".")
        self.git("commit", "-qm", "seed")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-qu", "origin", "main")

    def git(self, *args, remote=False):
        return subprocess.check_output(["git", "-C", str(self.remote if remote else self.root), *args]).decode().strip()

    def remote_head(self):
        return self.git("rev-parse", "refs/heads/main", remote=True)

    def configure(self, setting):
        self.v.config_toml.write_bytes(("[git]\n" + setting + "\n").encode())
        self.git("add", "state/memcore.toml")
        self.git("commit", "-qm", "policy")
        self.git("push", "-q")
        return self.remote_head()

    def nightly(self, **kw):
        return run_nightly(self.root, sources="", use_daemon=False, **kw)


class Transactions(GitVaultFixture, unittest.TestCase):
    def ingest(self):
        source = self.root.parent / "one.jsonl"
        source.write_text(json.dumps({"timestamp": STAMP, "type": "response_item", "payload": {
            "role": "user", "type": "message", "content": "这次要把项目中的所有公开资料重新归档整理，配色采用蓝色。"}}), encoding="utf-8")
        provider = ScriptedLLMProvider(handler=response)
        result = run_nightly(self.root, sources="codex", use_daemon=False, provider=provider,
                             source_overrides={"codex_glob": str(source), "imports_path": self.root / "absent"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["batches_run"], 1)
        self.assertTrue(self.v.cursors_snapshot.exists())
        self.assertEqual(len(result["results"][0]["created_ids"]), 1)
        return result

    def append(self):
        return append_proposal(self.root, "C", "evidence", sync_git=True)

    def disabled(self, setting):
        head = self.configure(setting)
        with patch("memcore.ops.git_sync._push_checked", side_effect=AssertionError):
            self.assertFalse(self.append()["git"]["committed"])
            self.ingest()
            self.assertTrue(self.nightly()["ok"])
            set_sync_pending(self.v, True)
            self.assertFalse(retry_pending_git_sync(self.v)["committed"])
            self.assertFalse(git_sync_vault(self.root)["committed"])
            self.nightly(hourly_check=True)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.remote_head(), head)

    def test_disabled(self):
        self.disabled("enabled = false")

    def test_auto_commit_off(self):
        self.disabled("enabled = true\nauto_commit = false")

    def test_local_only(self):
        head = self.configure("enabled = true\nauto_push = false")
        with patch("memcore.ops.git_sync._push_checked", side_effect=AssertionError):
            self.assertEqual(self.append()["git"]["state"], "committed_local")
            self.assertEqual(self.ingest()["git"]["state"], "committed_local")
            self.assertEqual(self.git("rev-list", "--count", head + "..HEAD"), "2")
            set_sync_pending(self.v, True)
            self.assertFalse(retry_pending_git_sync(self.v)["pushed"])
            self.assertTrue(self.nightly()["ok"])
            self.assertEqual(check_dirty_managed_tree(self.root), [])
            self.assertEqual(self.remote_head(), head)

    def test_every_write_then_due_nightly(self):
        self.configure("enabled = true\nauto_push = true")
        prev = self.doc.read_bytes()
        def check(result):
            self.assertTrue(result["git"]["pushed"], result)
            self.assertEqual(self.git("rev-parse", "HEAD"), self.remote_head())
            self.assertEqual(self.git("status", "--porcelain"), "")
            run = self.nightly(hourly_check=True, now_dt=datetime.now().astimezone() + timedelta(days=2))
            self.assertTrue(run["ok"], run)
            self.assertEqual(run["status"], "noop")
        check(self.append())
        check(approve_proposal(self.root, 1, 1, sync_git=True))
        check(reject_proposal(self.root, 1, embed=False, sync_git=True))
        self.assertEqual(append_proposal(self.root, "B", "new")["added"], 0)
        self.assertEqual(append_proposal(self.root, "C", "new")["added"], 0)
        impact = inspect_forget_impact(self.v, "m1")
        self.assertEqual(impact["target_sha256"], hashlib.sha256(prev).hexdigest())
        result = forget_memory(self.v, "m1", use_daemon=False, sync_git=True,
                               expected_impact_digest=impact["impact_digest"])
        check(result)
        check(undo_transaction(self.v, result["tx_id"], use_daemon=False, sync_git=True))
        self.assertEqual(self.doc.read_bytes(), prev)
        self.assertTrue(self.ingest()["git"]["pushed"])

    def test_transport_retry(self):
        self.git("remote", "set-url", "origin", str(self.root.parent / "missing.git"))
        failed = self.append()["git"]
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["committed"] and failed["persisted"] and failed["retryable"])
        self.assertEqual(failed["state"], "persisted_unbacked")
        self.assertTrue(sync_pending(self.v))
        self.git("remote", "set-url", "origin", str(self.remote))
        self.assertTrue(retry_pending_git_sync(self.v)["pushed"])
        self.assertFalse(sync_pending(self.v))
        self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD"))

    def test_same_file_after_write(self):
        old = tx_git.publish_tree
        def edit(paths, tx, save):
            self.approved = paths.profile_md.read_bytes()
            paths.profile_md.write_bytes(self.approved + b"manual draft\n")
            return old(paths, tx, save)
        with patch.object(tx_git, "publish_tree", edit):
            result = self.append()["git"]
        self.assertEqual(result["warning"], "dirty_worktree")
        blob = subprocess.check_output(["git", "-C", str(self.root), "cat-file", "blob", "HEAD:PROFILE.md"])
        self.assertEqual(blob, self.approved)
        self.assertEqual(self.v.profile_md.read_bytes(), self.approved + b"manual draft\n")
        self.assertFalse(self.git("diff", "--cached", "--name-only"))
        self.assertEqual(self.git("diff", "--name-only"), "PROFILE.md")
        self.assertFalse(list(self.v.index_dir.glob("git-tx-*")))

    def crash(self):
        with patch.object(tx_git, "publish_tree", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            self.append()
        pending = pending_file(self.v)
        self.assertTrue(pending.exists())
        if os.name == "posix":
            self.assertEqual(pending.stat().st_mode & 0o777, 0o600)
        for flag in ("dry_run", "sample_run"):
            preview = self.nightly(**{flag: True})
            self.assertTrue(preview["pending_git_tx"])
            self.assertIn("PROFILE.md", preview["dirty_managed_paths"])
        self.assertTrue(pending.exists())

    def test_recover_before_dirty(self):
        self.crash()
        self.assertTrue(self.nightly()["ok"])
        self.assertFalse(pending_file(self.v).exists())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD"))

    def test_recover_conflict(self):
        self.crash()
        self.v.working_md.write_bytes(b"other")
        self.assertEqual(tx_git.recover_pending_git_tx(self.v)["conflict_paths"], ["working.md"])
        self.v.profile_md.write_bytes(b"new draft")
        with patch("memcore.ops.nightly.scan_codex", side_effect=AssertionError):
            result = run_nightly(self.root, sources="codex", use_daemon=False)
        self.assertEqual(result["status"], "draft_conflict")
        self.assertIn("PROFILE.md", result["conflict_paths"])
        with self.assertRaisesRegex(ConflictError, "pending_tx_draft_conflict"):
            self.append()
        self.assertTrue(pending_file(self.v).exists())
        self.assertEqual(self.v.profile_md.read_text(encoding="utf-8"), "new draft")

    def test_interrupted_index(self):
        old = git_snapshot._update
        def stop(root, blobs, index=None):
            if index is None:
                raise InterruptedError
            old(root, blobs, index)
        with patch.object(git_snapshot, "_update", stop), self.assertRaises(InterruptedError):
            self.append()
        head = self.git("rev-parse", "HEAD")
        self.assertTrue(retry_pending_git_sync(self.v)["pushed"])
        self.assertEqual(head, self.remote_head())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_verify_and_preflight(self):
        self.v.working_md.write_bytes(b"draft")
        with self.assertRaisesRegex(ConflictError, "dirty_managed_tree"):
            self.append()
        self.git("add", "working.md")
        with self.assertRaisesRegex(ConflictError, "staged_changes"):
            self.append()
        with self.assertRaises(ValueError):
            tx_git.commit_snapshot_tx(self.v, {"observations/../x.md": "bad"}, {}, "bad")
        self.assertFalse(pending_file(self.v).exists())

    def test_wrong_blob_stops_before_ref(self):
        old = git_snapshot._git
        def wrong(root, command, *args, **kw):
            return b"wrong" if command == "cat-file" else old(root, command, *args, **kw)
        with patch.object(git_snapshot, "_git", wrong), self.assertRaisesRegex(RuntimeError, "commit bytes"):
            self.append()
        self.assertEqual(self.git("rev-parse", "HEAD"), self.remote_head())
        self.assertTrue(pending_file(self.v).exists())

    def test_stale_approval(self):
        page = list_proposals(self.root)
        self.assertEqual(page["profile_sha256"], profile_version_sha256(self.v))
        a, b = [p["proposal_id"] for p in page["proposals"]]
        with self.assertRaisesRegex(ConflictError, "proposal_not_found"):
            reject_proposal(self.root, 1, proposal_id=b, embed=False)
        approve_proposal(self.root, section_num=1, proposal_id=a, expected_profile_sha256=page["profile_sha256"])
        for kw in (dict(proposal_id=a), dict(expected_profile_sha256=page["profile_sha256"])):
            with self.assertRaises(ConflictError):
                approve_proposal(self.root, 1, 1, **kw)
        now = list_proposals(self.root)["proposals"]
        self.assertEqual([(p["index"], p["proposal_id"]) for p in now], [(1, b)])
        dup = parse_proposals("## 9\n- [ ] A\n- [ ] A")
        self.assertEqual(len({i.proposal_id for i in dup}), 2)

    def test_reject_interrupt(self):
        path = self.v.state_dir / "rejected_proposals.json"
        old = batch.atomic_write_text
        def stop(p, *args, **kw):
            if p == path:
                raise InterruptedError
            old(p, *args, **kw)
        with patch.object(batch, "atomic_write_text", stop), self.assertRaises(InterruptedError):
            reject_proposal(self.root, 1, embed=False, sync_git=True)
        self.assertTrue(batch.manifest(self.v).is_file())
        self.assertFalse(path.exists())
        reconcile_crash_state(self.v, False)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["rejected"][0]["content"], "A")
        self.assertEqual([p["content"] for p in list_proposals(self.root)["proposals"]], ["B"])
        self.assertTrue(self.append()["git"]["pushed"])
        self.assertFalse(pending_file(self.v).exists())

    def test_duplicate(self):
        other = self.v.observations_dir / "other.md"
        other.write_bytes(self.doc.read_bytes())
        for fn in (inspect_forget_impact, forget_memory):
            with self.assertRaisesRegex(ValueError, "Ambiguous mem_id: m1"):
                fn(self.v, "m1")
        other.write_bytes(b"")
        tx = forget_memory(self.v, "m1", use_daemon=False)
        other.write_bytes(self.doc.read_bytes())
        with self.assertRaisesRegex(ValueError, "Ambiguous mem_id"):
            undo_transaction(self.v, tx["tx_id"], use_daemon=False)

    def test_impact_changes(self):
        for path, change in [
            (self.v.observations_dir / "other.md", "1. 同源 <!-- mem:id=m2 src=agy:x@L8-L9 -->"),
            (self.v.state_dir / "working.json", json.dumps(dict(items=[dict(item_id="w", topic="kv", entity_ids=["kv"])]))),
            (self.v.profile_md, "- [ ] 核对 | m1\n"),
            (self.doc, "\nextra\n"),
        ]:
            with self.subTest(name=path.name):
                expected = inspect_forget_impact(self.v, "m1")["impact_digest"]
                path.write_bytes((path.read_bytes() if path.exists() else b"") + change.encode())
                before = self.doc.read_bytes()
                with self.assertRaisesRegex(ConflictError, "forget_impact_stale"):
                    forget_memory(self.v, "m1", expected_impact_digest=expected, use_daemon=False)
                self.assertEqual(self.doc.read_bytes(), before)
                self.assertFalse((self.v.state_dir / "undo_log.jsonl").exists())

    def test_drift_before_scan(self):
        original = Path.read_bytes
        def edit(p):
            if p == self.doc and not original(p).endswith(b"manual"):
                p.write_bytes(original(p) + b"manual")
            return original(p)
        with patch.object(Path, "read_bytes", edit), self.assertRaises(FileDriftError):
            forget_memory(self.v, "m1", use_daemon=False)
        self.assertTrue(self.doc.read_bytes().endswith(b"manual"))
        self.assertNotIn("retracted", self.doc.read_text(encoding="utf-8"))

    def test_undo_log_drift(self):
        tid = forget_memory(self.v, "m1", use_daemon=False)["tx_id"]
        original = Path.read_text
        log = self.v.state_dir / "undo_log.jsonl"
        before = self.doc.read_bytes()
        def edit(p, *args, **kw):
            result = original(p, *args, **kw)
            if p == log:
                p.write_text(result + '{"tx_id":"concurrent"}\n', encoding="utf-8")
            return result
        with patch.object(Path, "read_text", edit), self.assertRaises(FileDriftError):
            undo_transaction(self.v, tid, use_daemon=False)
        self.assertEqual(before, self.doc.read_bytes())
        self.assertIn("concurrent", log.read_text(encoding="utf-8"))

    def test_duplicate_same_file(self):
        self.doc.write_bytes(self.doc.read_bytes() * 2)
        for fn in (inspect_forget_impact, forget_memory):
            with self.assertRaisesRegex(ValueError, "Ambiguous mem_id: m1"):
                fn(self.v, "m1")

    def test_retry_after_disabling_push(self):
        self.crash()
        self.v.config_resolved_json.write_bytes(b'{"git":{"auto_push":false}}')
        upstream = self.remote_head()
        with patch("memcore.ops.git_sync._push_checked", side_effect=AssertionError):
            result = retry_pending_git_sync(self.v)
            self.assertEqual(result["state"], "committed_local")
            self.assertTrue(self.nightly()["ok"])
        self.assertEqual(upstream, self.remote_head())
        self.assertNotEqual(upstream, self.git("rev-parse", "HEAD"))

    def test_local_snapshot_unchanged(self):
        result = tx_git.commit_snapshot_tx(self.v, {"PROFILE.md": self.v.profile_md.read_bytes().decode()}, {}, "noop")
        self.assertEqual(result["state"], "nothing_to_commit")
        self.assertFalse(pending_file(self.v).exists())
        self.assertFalse(result["pushed"])
