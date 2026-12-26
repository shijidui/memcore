"""M2 Entity Registry, Bounded L1 Working State Machine, Slicer/Redact & Corpus Migration Tests."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from memcore.config import VaultPaths
from memcore.ingest.redact import filter_and_redact_turns, redact_sensitive_text
from memcore.ingest.slicer import (
    Turn,
    collect_committed_spans,
    filter_uncommitted_slices,
    slice_session_turns,
)
from memcore.state.entities import (
    EntityRegistry,
    EntitySpec,
    EntityValidationError,
)
from memcore.state.migrate import migrate_vault
from memcore.state.working_sm import (
    WorkingItem,
    WorkingState,
    apply_working_ops,
    archive_expired_pulses,
    format_working_archive_jsonl,
    render_working_md,
)
from memcore.storage.crash_protocol import read_ssot_rev, reconcile_crash_state


def synthetic_entities():
    terms = [("ent_orbit_tiles", "OrbitTiles", "tile_filter"), ("ent_orbit_codec", "ByteBox", "ByteBlock"),
             ("ent_leaf_notes", "leaf-notes", "LeafSite"), ("ent_orbitdesk", "ISH", "OrbitDesk")]
    terms.extend((f"ent_demo_{i}", f"DemoKit{i}", f"KitNode{i}") for i in range(4))
    return {"entities": [dict(entity_id=eid, aliases=[name], anchors=[anchor],
                              workspace_globs=["*/" + name.lower()]) for eid, name, anchor in terms]}


class M2StateAndMigrateTests(unittest.TestCase):
    def test_entity_registry_validates_fixture_and_blocks_generic_words(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ent_path = Path(tmp) / "entities.json"
            ent_path.write_text(json.dumps(synthetic_entities()))
            reg = EntityRegistry.from_file(ent_path)
        self.assertGreaterEqual(len(reg.entities), 8)
        self.assertIn("ent_orbit_tiles", reg.match_text("排查 tile_filter 显式向量类型"))
        self.assertIn("ent_orbit_codec", reg.match_text("ByteBlock 一元算子补齐"))
        self.assertIn("ent_leaf_notes", reg.match_text("leaf-notes 静态站构建完成"))
        # Boundary safety: "radish" must NOT match "ISH"
        self.assertNotIn("ent_orbitdesk", reg.match_text("eat fresh radish today"))
        # Generic tech & AI-tool queries without personal entity aliases match nothing
        self.assertEqual(reg.match_text("C++20 矩阵乘法 SIMD 怎么优化"), [])
        self.assertEqual(reg.match_text("RISC-V xv6 OSTEP Pagefind Claude Code"), [])
        self.assertIn("ent_orbit_tiles", reg.match_workspace(["/tmp/workspace/orbittiles"]))
        self.assertEqual(reg.match_workspace(["/tmp/workspace/matrix-lib"]), [])

        for bad_word in (
            "矩阵", "核心", "个人", "C++", "C++20", "Python", "SIMD", "算法",
            "RISC-V", "Pagefind", "xv6", "OSTEP", "CSAPP", "Claude Code", "Codex", "Antigravity",
        ):
            with self.assertRaises(EntityValidationError):
                EntityRegistry([EntitySpec("ent_bad", "Bad", aliases=(bad_word,), anchors=(), workspace_globs=())])

    def test_b08_working_sm_anti_equal_replacement_and_2100_char_bound(self) -> None:
        state = WorkingState(
            updated_at="2026-12-18",
            items=[
                WorkingItem("w-dec-codec", "decisions", "ByteBlock", "是否补齐压缩接口待拍板", ["ent_orbit_codec"], updated_at="2026-12-15"),
                WorkingItem("w-emo-old", "emotional_pulse", "旧情绪", "十二天前有点焦虑", [], updated_at="2026-12-01"),
            ],
        )
        # Pure in-memory transition: upsert new item without mentioning ByteBlock -> ByteBlock MUST survive!
        res = apply_working_ops(
            state,
            [
                {"op": "upsert", "section": "mainlines", "topic": "orbit上游", "summary": "同步演示分支更新", "entity_ids": ["ent_orbit"]},
                {"op": "resolve", "item_id": "w-dec-codec", "resolution_note": ""},  # Missing reason -> rejected!
            ],
            today="2026-12-19",
        )
        self.assertEqual(res["upserted"], 1)
        self.assertEqual(res["resolved"], 0)
        self.assertEqual(len(res["rejected_ops"]), 1)
        self.assertEqual(res["archived_records"], [])
        self.assertIn("w-dec-codec", {it.item_id for it in state.items})

        # Stale >10d emotional pulse auto-archived in memory, non-pulse items never auto-deleted
        archived = archive_expired_pulses(state, today="2026-12-19", ttl_days=10)
        self.assertEqual([a["item"]["item_id"] for a in archived], ["w-emo-old"])

        # Stress test: 15 verbose mainlines -> 0 items deleted in state, rendered <= 2100 chars
        ops = [
            {
                "op": "upsert",
                "section": "mainlines",
                "topic": f"活跃主线{i:02d}",
                "summary": f"第{i:02d}条详细工程进展描述，包含构建、测试、验收与排期细节，验证确定性裁剪预算不丢源数据。",
            }
            for i in range(1, 16)
        ]
        apply_working_ops(state, ops, today="2026-12-19")
        self.assertGreaterEqual(len([it for it in state.items if it.section == "mainlines"]), 15)
        rendered = render_working_md(state, max_chars=2100)
        self.assertLessEqual(len(rendered), 2100, f"Rendered working.md exceeded 2100 chars: {len(rendered)}")
        self.assertIn("另有", rendered)
        self.assertIn("state/working.json", rendered)
        self.assertIn("ByteBlock", rendered)

        # Explicit resolve with valid reason returns archive record cleanly
        r2 = apply_working_ops(
            state,
            [{"op": "resolve", "item_id": "w-dec-codec", "resolution_note": "已确认不加 neg"}],
            today="2026-12-19",
        )
        self.assertEqual(r2["resolved"], 1)
        self.assertNotIn("w-dec-codec", {it.item_id for it in state.items})
        jsonl = format_working_archive_jsonl("", archived + r2["archived_records"])
        arch_lines = [json.loads(ln) for ln in jsonl.splitlines() if ln.strip()]
        self.assertEqual(len(arch_lines), 2)

    def test_b09_pii_redaction_preserves_versions_and_strips_private_turns(self) -> None:
        gh_tok = "ghp_" + "1234567890abcdefghij12345"
        oa_tok = "sk-proj-" + "1234567890abcdefghij123456"
        gg_tok = "AIza" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe"
        sample = (
            f"OpenAI key {oa_tok}, GitHub {gh_tok}, "
            f"AWS AKIAIOSFODNN7EXAMPLE, Google {gg_tok}, "
            "Slack xoxb-1234567890-abcdef, Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456\n"
            "Authorization: Bearer topsecret123456789\n"
            "Cookie: session_id=secretcookie\n"
            "URL https://example.com/dl?token=my_secret_tok&sig=deadbeef&page=2\n"
            "Phone 13812345678 Email alice.dev@example.org SSH ~/.ssh/id_ed25519\n"
            "Public IP 47.92.118.23 LAN 192.168.1.10 Loopback 127.0.0.1\n"
            "Legacy apik:98765432-abcd-ef01 and DEEPSEEK_API_KEY=abc123456789xyz "
            "MY_SECRET_TOKEN: \"super secret val 99\" DB_PASSWORD=my_pass_word123 DB_PWD=1234 DB_PASS=shortp PGPASS=pgsec "
            "PWD=/workspace/demo/app OLDPWD=/tmp BYPASS=1 "
            "SHORT_TOKEN=abcd curl -H \"X-Api-Key: inline_hdr_secret\" --header 'Cookie: sid=curl_cookie'\n"
            "Versions: bge-small-zh-v1.5.0 Python 3.14.8 version 1.2.3.4"
        )
        red = redact_sensitive_text(sample)
        for leaked in (
            "sk-proj-1234567890", "ghp_1234567890", "AKIAIOSFODNN7EXAMPLE", "AIzaSyDaGmWKa4",
            "xoxb-1234567890", "eyJhbGciOiJIUzI1NiJ9", "topsecret123456789", "secretcookie",
            "my_secret_tok", "deadbeef", "13812345678", "alice.dev@example.org", "id_ed25519",
            "47.92.118.23", "192.168.1.10", "apik:98765432", "abc123456789xyz",
            "super secret val 99", "my_pass_word123", "1234", "shortp", "pgsec", "abcd", "inline_hdr_secret", "curl_cookie",
        ):
            self.assertNotIn(leaked, red, f"Sensitive token leaked: {leaked}")
        # Must NOT false-redact POSIX PWD/OLDPWD/BYPASS, versions, or loopback 127.0.0.1
        self.assertIn("PWD=/workspace/demo/app", red)
        self.assertIn("OLDPWD=/tmp", red)
        self.assertIn("BYPASS=1", red)
        self.assertIn("v1.5.0", red)
        self.assertIn("3.14.8", red)
        self.assertIn("version 1.2.3.4", red)
        self.assertIn("127.0.0.1", red)
        self.assertIn("page=2", red)

        turns = [
            Turn(1, "2026-12-18 10:00", "user", "正常技术讨论"),
            Turn(2, "2026-12-18 10:01", "assistant", "正常回复"),
            Turn(3, "2026-12-18 10:02", "user", "#私密 别记这轮 个人银行卡密码123456"),
            Turn(4, "2026-12-18 10:03", "tool", "工具输出敏感数据999999"),
            Turn(5, "2026-12-18 10:03", "assistant", "好的，这轮隐私内容我不会记录"),
            Turn(6, "2026-12-18 10:04", "user", "继续讨论矩阵库"),
        ]
        cleaned, skipped = filter_and_redact_turns(turns)
        self.assertEqual(skipped, 3)
        self.assertEqual([t.line_no for t in cleaned], [1, 2, 6])

    def test_slicer_lossless_2_turn_overlap_and_committed_span_filter(self) -> None:
        turns = [Turn(i * 2, f"2026-12-18 10:{i:02d}", "user" if i % 2 else "assistant", f"第{i}轮内容" + ("甲乙" * 40)) for i in range(1, 16)]
        slices = slice_session_turns("agy:slice01", turns, max_chars=700, overlap_turns=2)
        self.assertGreaterEqual(len(slices), 3)
        self.assertEqual([t for sl in slices for t in sl.turns], turns)
        self.assertEqual(len(slices[0].context_turns), 0)
        self.assertEqual(len(slices[1].context_turns), 2)
        self.assertIn("[前段上下文衔接，勿重复提炼]", slices[1].formatted_text)

        with tempfile.TemporaryDirectory() as tmp:
            obs_dir = Path(tmp) / "observations"
            obs_dir.mkdir()
            (obs_dir / "2026-12-18.md").write_text(
                f"# 观察日志\n\n## 今日样本\n\n1. 已落盘 <!-- mem:id=20261218-aa1122 type=fact src={slices[0].span_tag} -->\n",
                encoding="utf-8",
            )
            committed = collect_committed_spans(obs_dir)
            remaining = filter_uncommitted_slices(slices, committed)
            self.assertEqual(len(remaining), len(slices) - 1)
            self.assertNotIn(slices[0], remaining)

    def test_b12_sandbox_65_files_double_migrate_idempotent_and_bitemporal_index(self) -> None:
        """Exercise multi-file migration from legacy observations without host data."""
        with tempfile.TemporaryDirectory(prefix="memcore_m2_mig_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir()
            paths.state_dir.mkdir()
            (paths.state_dir / "entities.json").write_text(json.dumps(synthetic_entities()))
            paths.working_md.write_text("## 近期主线与进展\n" + "".join(f"- **事项{i}**：跟进测试\n" for i in range(12)))
            for i in range(65):
                day = date(2026, 1, 1) + timedelta(days=i)
                entries = "".join(f"{j}. **OrbitTiles 第{i}批。** tile_filter 更新用例 {j}。\n" for j in range(1, 8))
                (paths.observations_dir / f"{day}.md").write_text(
                    "## 今日样本\n" + entries + "\n## 观察中\n- ByteBlock 旧方案。 <!-- expired: 2026-04-01 -->\n")

            r1 = migrate_vault(paths, apply=True, use_daemon=False)
            r2 = migrate_vault(paths, apply=True, use_daemon=False)
            self.assertEqual(r1["files_scanned"], 65)
            self.assertGreaterEqual(r1["to_migrate"], 400)
            self.assertEqual(r2["files_changed"], 0, "2nd migrate --apply must produce 0 changed files")
            self.assertEqual(r2["to_migrate"], 0, "2nd migrate --apply must have 0 unmigrated entries")
            self.assertEqual(r2["already_migrated"], r1["total_entries"])
            self.assertTrue((paths.state_dir / "working.json").is_file())
            self.assertGreaterEqual(r1["working_items"], 10)
            self.assertGreaterEqual(read_ssot_rev(paths), 1, "migrate --apply must bump state/ssot.rev via FourStepCommitter")
            self.assertFalse(reconcile_crash_state(paths, use_daemon=False)["reconciled"])

            # Verify bi-temporal index.sqlite integrity (active + inactive in chunks, strictly active in chunks_fts)
            conn = sqlite3.connect(f"file:{paths.index_db}?mode=ro", uri=True)
            try:
                active = conn.execute("SELECT count(*) FROM chunks WHERE status = 'active'").fetchone()[0]
                inactive = conn.execute("SELECT count(*) FROM chunks WHERE status != 'active'").fetchone()[0]
                fts_cnt = conn.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
                self.assertEqual(active, r1["by_status"].get("active", 0))
                self.assertEqual(inactive, r1["total_entries"] - active)
                self.assertGreaterEqual(inactive, 65)
                self.assertEqual(fts_cnt, active, "chunks_fts must strictly index active rows only")
            finally:
                conn.close()

    def test_conflict_flag_and_profile_proposals_section9_4col_and_rejection_suppression(self) -> None:
        """P1: §9 writes 4-col profile_ctl format, removes （暂无）, and suppresses rejected_proposals.json."""
        import array
        from memcore.ingest.pipeline import RawSessionInput, run_ingest_batch
        from memcore.providers.llm import ScriptedLLMProvider
        from memcore.storage.index_db import sync_index_db

        with tempfile.TemporaryDirectory() as tmp:
            paths = VaultPaths.from_dir(tmp)
            paths.observations_dir.mkdir(parents=True, exist_ok=True)
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.profile_md.write_text(
                "# PROFILE\n\n## 1 身份\n- 测试\n\n## 9 提案区（待本人裁决）\n\n（暂无）\n",
                encoding="utf-8",
            )
            (paths.state_dir / "rejected_proposals.json").write_text(
                json.dumps({"schema_version": 1, "rejected": [{"content": "每天早上五点起床晨跑", "reason": "不符"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            (paths.observations_dir / "2026-12-18.md").write_text(
                "# 观察日志 · 2026-12-18\n\n## 今日样本\n\n1. **读研方向偏好。** 长期计划读研偏底层方向。 <!-- mem:id=20261218-bb0011 type=fact -->\n",
                encoding="utf-8",
            )
            sync_index_db(paths, use_daemon=False)
            c_idx = sqlite3.connect(str(paths.index_db))
            c_idx.execute(
                "UPDATE chunks SET dim = 4, vec = ? WHERE mem_id = '20261218-bb0011'",
                (array.array("f", [1.0, 0.0, 0.0, 0.0]).tobytes(),),
            )
            c_idx.commit()
            c_idx.close()

            sess = RawSessionInput("agy:prop1", [Turn(1, "2026-12-19 20:00", "user", "读研方向偏底层或转应用层 | 还在摇摆")])
            cand = {
                "section": "sample", "source_id": "agy:prop1", "event_date": "2026-12-19",
                "memory_type": "fact", "title": "读研方向摇摆",
                "fact": "读研方向偏底层或转应用层 | 还在摇摆",
                "evidence_spans": [{"turn_idx": 0, "quote": "读研方向偏底层或转应用层 | 还在摇摆"}],
            }
            payload = {
                "memory_candidates": [cand],
                "working_ops": [],
                "profile_proposals": [
                    {"content": "习惯每天早上五点起床去晨跑", "evidence": "误判", "rationale": "r", "risk": "k"},
                    {"content": "写代码前要求先对齐不变量", "evidence": "3次(12-01..12-19)", "rationale": "稳定习惯", "risk": "无"},
                ],
            }
            ext_llm = ScriptedLLMProvider([json.dumps(payload)])
            nli_llm = ScriptedLLMProvider([json.dumps({"verdict": "ENTAILED", "reason": "ok"})])
            rec_llm = ScriptedLLMProvider([json.dumps({"action": "CONFLICT_FLAG", "old_mem_id": "20261218-bb0011", "reason": "方向存在矛盾"})])

            run_ingest_batch(
                paths, [sess], extract_provider=ext_llm, nli_provider=nli_llm, reconcile_provider=rec_llm,
                today="2026-12-19", candidate_vectors={0: [0.92, 0.3919, 0.0, 0.0]},
            )
            prof_txt = paths.profile_md.read_text(encoding="utf-8")
            self.assertNotIn("（暂无）", prof_txt)
            self.assertNotIn("晨跑", prof_txt, "Rejected proposal must be suppressed")

            from memcore.state import profile_ctl

            parsed = profile_ctl.parse_proposals(prof_txt)
            self.assertEqual(len(parsed), 2)
            for item in parsed:
                self.assertTrue(item.content and item.evidence and item.rationale and item.risk)
            self.assertIn("｜", parsed[1].content, "Embedded pipe must be escaped to fullwidth ｜")


if __name__ == "__main__":
    unittest.main(verbosity=2)
