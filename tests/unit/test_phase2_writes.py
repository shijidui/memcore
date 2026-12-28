"""Phase 2A & 2B tests: transactional manual remember, profile section editing, cursor browsing, and whitelisted doctor."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import tempfile
import time
import unittest
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.mcp.errors import PolicyError
from memcore.ops.forget_undo import forget_memory, inspect_forget_impact
from memcore.ops.remember import remember_memory
from memcore.ops.tx_git import ConflictError
from memcore.state.profile_edit import parse_profile_sections, update_profile_section
from memcore.storage.index_db import sync_index_db
from memcore.ui import views_ui
from memcore.ui.api import Settings, UIApp
from test_m5b_tx_git import GitVaultFixture


SAMPLE_PROFILE = """# PROFILE · 个人画像

## 1 身份与称呼（最后核实 2026-01-01）

- 称呼：测试用户

## 2 当前状态

- 只读状态节

## 3 目标与约束（最后核实 2026-01-01）

- 保持简洁

## 4 学习和工作方式

## 5 日常生活

## 6 沟通偏好

## 7 待确认事项

---

## 8 修改规则

私有协议内容，严禁暴露。

## 9 待核对提案

- [ ] 保持每日备份 | 证据：测试
"""


class Phase2ATests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.v.profile_md.write_text(SAMPLE_PROFILE, encoding="utf-8")

    def test_remember_idempotency_cross_day_and_conflicts(self):
        raw_key = "secret-client-req-key-991"
        r1 = remember_memory(
            self.v, "Use SQLite WAL mode for local indexes", title="Storage rule",
            memory_type="project_decision", entity_ids=["proj_alpha"], idempotency_key=raw_key,
            use_daemon=False, today="2026-12-26",
        )
        self.assertTrue(r1["ok"] and not r1["idempotent_replay"])
        self.assertTrue(r1["mem_id"].startswith("u-") and len(r1["mem_id"]) == 26)
        doc_text = (self.v.observations_dir / "2026-12-26.md").read_text(encoding="utf-8")
        self.assertNotIn(raw_key, doc_text)

        # Replay on a DIFFERENT date must match by deterministic 96-bit ID and never duplicate.
        r2 = remember_memory(
            self.v, "Use SQLite WAL mode for local indexes", title="Storage rule",
            memory_type="project_decision", entity_ids=["proj_alpha"], idempotency_key=raw_key,
            use_daemon=False, today="2026-12-27",
        )
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r2["mem_id"], r1["mem_id"])
        self.assertEqual(r2["doc_date"], "2026-12-26")
        self.assertFalse((self.v.observations_dir / "2026-12-27.md").exists())

        # Same key with different payload -> 409 idempotency_conflict.
        with self.assertRaises(ConflictError) as cm:
            remember_memory(
                self.v, "Different content", title="Storage rule",
                memory_type="project_decision", entity_ids=["proj_alpha"], idempotency_key=raw_key,
                use_daemon=False, today="2026-12-27",
            )
        self.assertEqual(cm.exception.code, "idempotency_conflict")

        # Retracted manual memory must NEVER be resurrected by replaying the same key.
        impact = inspect_forget_impact(self.v, r1["mem_id"])
        forget_memory(self.v, r1["mem_id"], expected_impact_digest=impact["impact_digest"], use_daemon=False)
        with self.assertRaises(ConflictError) as cm2:
            remember_memory(
                self.v, "Use SQLite WAL mode for local indexes", title="Storage rule",
                memory_type="project_decision", entity_ids=["proj_alpha"], idempotency_key=raw_key,
                use_daemon=False, today="2026-12-27",
            )
        self.assertEqual(cm2.exception.code, "idempotency_conflict_inactive")

    def test_remember_privacy_redaction_and_roundtrip_syntax_guard(self):
        with self.assertRaises(PolicyError):
            remember_memory(self.v, "这是秘密 #私密 别存", use_daemon=False)

        # Redacts email safely and succeeds.
        res = remember_memory(self.v, "Contact alice@example.org for reviews", title="Contact", use_daemon=False, today="2026-12-27")
        self.assertIn("[REDACTED_EMAIL]", res["fact"])
        self.assertNotIn("alice@example.org", (self.v.observations_dir / "2026-12-27.md").read_text(encoding="utf-8"))

        # Reserved syntax that alters parsed semantics must be rejected without mutating files.
        before = (self.v.observations_dir / "2026-12-27.md").read_bytes()
        for bad in ("**fake bold** rest", "fact → inferred", "status superseded by=other", "note <!-- mem:id=x -->"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    remember_memory(self.v, bad, use_daemon=False, today="2026-12-27")
        self.assertEqual(before, (self.v.observations_dir / "2026-12-27.md").read_bytes())

    def test_remember_concurrent_appends(self):
        def worker(i: int):
            return remember_memory(self.v, f"Concurrent entry number {i}", title=f"Item {i}", use_daemon=False, today="2026-12-27")

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(6)))
        self.assertEqual(len({r["mem_id"] for r in results}), 6)
        browsed = views_ui.browse_memories(self.v)
        self.assertEqual(browsed["facets"]["status"]["active"], 6)

    def test_profile_section_parse_edit_guards_and_conflicts(self):
        sections = parse_profile_sections(SAMPLE_PROFILE)
        self.assertEqual([s["section"] for s in sections], [1, 2, 3, 4, 5, 6, 7])
        self.assertNotIn("私有协议内容", str(sections))
        self.assertFalse(sections[1]["editable"])  # §2 read-only
        self.assertTrue(sections[0]["editable"])

        sha = hashlib.sha256(self.v.profile_md.read_bytes()).hexdigest()
        # Heading injection guards (spaces, tabs, CRLF, Unicode line breaks, bare # / ##, ---).
        for bad in ("## 8 伪造", "   ## 9 注入", "\t# 标题", "ok\r\n  ## 2", "ok\u2028## 8 Demo", "ok\u0085---", "#", "##", "---"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    update_profile_section(self.v, 3, bad, expected_profile_sha256=sha, use_daemon=False)

        # Non-canonical private headings (incl. nested ## 1 template inside §8) must hide from BOTH text & sections.
        from memcore.mcp import views
        for bad_hdr in ("## 8修改规则", "## § 8 修改规则"):
            malformed = f"## 7 待确认事项\n\n- ok\n\n{bad_hdr}\n```markdown\n## 1. 模板\nPRIVATE_MARKER\n```\n## 9 提案\n"
            self.assertNotIn("PRIVATE_MARKER", str(parse_profile_sections(malformed)))
            self.assertNotIn("PRIVATE_MARKER", views.profile_core(malformed))
            self.v.profile_md.write_bytes(malformed.encode("utf-8"))
            st_p, api_p = UIApp(Settings(self.v, False)).dispatch("/api/profile", {})
            self.assertEqual(st_p, 200)
            self.assertNotIn("PRIVATE_MARKER", str(api_p))
            self.assertNotIn("PRIVATE_MARKER", views.resource(self.v, "memcore://profile"))
            self.v.profile_md.write_bytes(SAMPLE_PROFILE.replace("## 8 修改规则", bad_hdr).encode("utf-8"))
            bad_sha = hashlib.sha256(self.v.profile_md.read_bytes()).hexdigest()
            with self.assertRaises(ValueError):
                update_profile_section(self.v, 7, "- clean", expected_profile_sha256=bad_sha, use_daemon=False)

        dup8 = SAMPLE_PROFILE + "\n## 8 重复私有\nsecret\n"
        self.v.profile_md.write_bytes(dup8.encode("utf-8"))
        dup8_sha = hashlib.sha256(self.v.profile_md.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            update_profile_section(self.v, 3, "- clean", expected_profile_sha256=dup8_sha, use_daemon=False)

        # Restore with exact CRLF/trailing whitespace in §8/§9 using write_bytes (Windows-safe) to verify byte preservation.
        exact_suffix = "---\r\n\r\n## 8 修改规则  \r\n\r\n私有协议内容，严禁暴露。\r\n\r\n## 9 待核对提案\r\n\r\n- [ ] 保持每日备份 | 证据：测试  \r\n"
        self.v.profile_md.write_bytes((SAMPLE_PROFILE.split("---\n", 1)[0] + exact_suffix).encode("utf-8"))
        sha = hashlib.sha256(self.v.profile_md.read_bytes()).hexdigest()

        with self.assertRaises(ValueError):
            update_profile_section(self.v, 2, "not allowed", expected_profile_sha256=sha, use_daemon=False)
        with self.assertRaises(ValueError):
            update_profile_section(self.v, 8, "not allowed", expected_profile_sha256=sha, use_daemon=False)

        t0 = time.perf_counter()
        upd = update_profile_section(
            self.v, 3, "- 优先简洁\n- 联系 bob@example.org",
            expected_profile_sha256=sha, verify_date="2026-12-27", use_daemon=False,
        )
        edit_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreaterEqual(edit_ms, 0.0)
        self.assertTrue(upd["ok"])
        new_raw = self.v.profile_md.read_bytes().decode("utf-8")
        self.assertIn("## 3 目标与约束（最后核实 2026-12-27）", new_raw)
        self.assertIn("[REDACTED_EMAIL]", new_raw)
        self.assertNotIn("bob@example.org", new_raw)
        self.assertIn("私有协议内容，严禁暴露。", new_raw)
        self.assertTrue(new_raw.endswith(exact_suffix))
        self.assertIn("- [ ] 保持每日备份 | 证据：测试", new_raw)

        # Stale SHA -> 409 conflict.
        with self.assertRaises(ConflictError) as cm:
            update_profile_section(self.v, 3, "- stale", expected_profile_sha256=sha, use_daemon=False)
        self.assertEqual(cm.exception.code, "profile_version_conflict")

        # Duplicate section heading in file -> refuse edit.
        self.v.profile_md.write_text(new_raw + "\n## 3 重复节\n- bad\n", encoding="utf-8")
        dup_sha = hashlib.sha256(self.v.profile_md.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            update_profile_section(self.v, 3, "- clean", expected_profile_sha256=dup_sha, use_daemon=False)


class Phase2BTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.state_dir.mkdir()
        self.v.observations_dir.mkdir()
        self.v.profile_md.write_text(SAMPLE_PROFILE, encoding="utf-8")
        (self.v.observations_dir / "2026-12-25.md").write_text(
            "## 今日样本\n"
            "1. **Alpha** First active fact <!-- mem:id=m1 type=fact ent=proj_a -->\n"
            "2. **Hidden** SecretCanary777 <!-- mem:id=m2 type=fact ent=proj_secret status=retracted at=2026-12-26 -->\n",
            encoding="utf-8",
        )
        (self.v.observations_dir / "2026-12-26.md").write_text(
            "## 今日样本\n"
            "1. **Beta** Second active decision <!-- mem:id=m3 type=project_decision ent=proj_b -->\n"
            "2. **Gamma** Third active preference <!-- mem:id=m4 type=preference ent=proj_a -->\n",
            encoding="utf-8",
        )
        sync_index_db(self.v, use_daemon=False)
        self.app = UIApp(Settings(self.v, False))

    def test_cursor_browse_and_retracted_redaction(self):
        # Default browse hides retracted and paginates stably.
        p1 = views_ui.browse_memories(self.v, limit=2)
        self.assertEqual([x["mem_id"] for x in p1["items"]], ["m4", "m3"])
        self.assertTrue(p1["has_more"] and p1["next_cursor"] == "2026-12-26|m3")
        p2 = views_ui.browse_memories(self.v, limit=2, cursor=p1["next_cursor"])
        self.assertEqual([x["mem_id"] for x in p2["items"]], ["m1"])
        self.assertFalse(p2["has_more"])

        # Retracted body & entity_ids must NOT leak through filter or facets when history disabled.
        ret_hidden = views_ui.browse_memories(self.v, status="retracted", query="SecretCanary777")
        self.assertEqual(ret_hidden["items"], [])
        all_hidden = views_ui.browse_memories(self.v, status="all")
        self.assertNotIn("SecretCanary777", str(all_hidden))
        self.assertNotIn("proj_secret", str(all_hidden["facets"]))

        # Server-controlled allow_retracted_history=True reveals it.
        ret_shown = views_ui.browse_memories(self.v, status="retracted", query="SecretCanary777", allow_retracted_history=True)
        self.assertEqual([x["mem_id"] for x in ret_shown["items"]], ["m2"])

    def test_doctor_whitelist_hides_origin_url_and_paths(self):
        priv_root = "/" + "Users" + "/private"
        fake = [
            ("git-backup", "WARN", "dirty=2, origin=https://secret-token@github.com/org/private.git?dirty=127"),
            ("embed-daemon", "FAIL", f"endpoint missing: {priv_root}/vault/.index/embed-daemon.sock"),
            ("sqlite-index", "PASS", "v2 active=3 inactive=1 unembedded=0 fts=3 index_rev=1/1 ssot_rev=1/1 wal=0B"),
            ("runtime-surface", "WARN", f"hooks=2/3 plists=1/2 daemon=stale daemon ({priv_root}/src/a.py)"),
        ]
        with patch("memcore.ui.api.run_doctor", return_value=fake):
            status, data = self.app.dispatch("/api/overview", {})
        self.assertEqual(status, 200)
        dumped = str(data)
        for secret in ("secret-token", "github.com", priv_root, "embed-daemon.sock", "src/a.py"):
            self.assertNotIn(secret, dumped)
        by_name = {c["name"]: c for c in data["checks"]}
        self.assertEqual(by_name["git-backup"]["metrics"], {"dirty": 2, "is_repo": True, "has_origin": True})
        self.assertEqual(by_name["sqlite-index"]["metrics"]["active"], 3)
        self.assertEqual(by_name["runtime-surface"]["metrics"]["hooks_ok"], 2)

    def test_ui_api_new_routes_and_search_diagnostics(self):
        # Search explicit vs hook & empty_reason
        st, priv = self.app.dispatch("/api/search", {"query": "test #私密"})
        self.assertEqual((st, priv["empty_reason"]), (200, "privacy"))
        st, blocked = self.app.dispatch("/api/search", {"query": "how to install sqlite", "mode": "hook"})
        self.assertEqual((st, blocked["empty_reason"]), (200, "policy_blocked"))
        st, ok_res = self.app.dispatch("/api/search", {"query": "Second active decision", "mode": "explicit"})
        self.assertEqual((st, ok_res["empty_reason"]), (200, ""))
        self.assertEqual(ok_res["hits"][0]["mem_id"], "m3")

        # Create via API (explicit section="样本") + idempotency + profile section edit via API
        st, created = self.app.dispatch("/api/memories/create", {
            "title": "API Note", "fact": "Created from workbench", "memory_type": "fact",
            "section": "样本", "entity_ids": ["proj_a"], "idempotency_key": "ui-key-1",
        })
        self.assertEqual(st, 200, created)
        st2, conflict = self.app.dispatch("/api/memories/create", {
            "title": "API Note", "fact": "Mutated payload", "idempotency_key": "ui-key-1",
        })
        self.assertEqual((st2, conflict["code"]), (409, "idempotency_conflict"))

        st, prof = self.app.dispatch("/api/profile", {})
        self.assertEqual(st, 200)
        self.assertEqual(len(prof["sections"]), 7)
        st, upd = self.app.dispatch("/api/profile/section", {
            "section": 7, "body": "", "expected_profile_sha256": prof["profile_sha256"],
        })
        self.assertEqual(st, 200, upd)
        self.assertNotEqual(upd["profile_sha256"], prof["profile_sha256"])


class Phase2GitTests(GitVaultFixture, unittest.TestCase):
    def test_remember_and_profile_edit_git_sync(self):
        self.configure("enabled=true\nauto_commit=true\nauto_push=true")
        self.app = UIApp(Settings(self.v, False))
        st, r = self.app.dispatch("/api/memories/create", {"fact": "Backed up via git", "title": "Git"})
        self.assertEqual(st, 200, r)
        self.assertTrue(r["git"]["committed"] and r["git"]["pushed"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        st, p = self.app.dispatch("/api/profile", {})
        st, u = self.app.dispatch("/api/profile/section", {
            "section": 1, "body": "- Updated profile line", "expected_profile_sha256": p["profile_sha256"],
        })
        self.assertEqual(st, 200, u)
        self.assertTrue(u["git"]["committed"] and u["git"]["pushed"])
        self.assertEqual(self.git("status", "--porcelain"), "")
