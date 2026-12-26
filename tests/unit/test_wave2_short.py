import json
import sqlite3
import tempfile
import unittest
from contextlib import closing

from memcore.collectors.models import filter_and_format_turns
from memcore.config import VaultPaths
from memcore.ops.nightly import run_nightly
from memcore.providers.llm import ScriptedLLMProvider


def row(text, role="user", day=22):
    return json.dumps(dict(timestamp=f"2026-12-{day}T00:00:00Z", type="response_item",
                           payload=dict(type="message", role=role, content=text))) + "\n"


def nightly(v, path, model, **kwargs):
    return run_nightly(v.root, sources="codex", no_commit=True, use_daemon=False, provider=model,
                       source_overrides=dict(codex_glob=str(path), imports_path=v.root / "absent"), **kwargs)


class ShortInput(unittest.TestCase):
    def test_short_semantics(self):
        for text in ("以后叫我阿明", "取消发布", "改成用 DOC 格式", "这个任务还没完成", "别上线", "换个名字"):
            self.assertTrue(filter_and_format_turns([("", "user", text)], "codex", "")[2], text)
        for text in ("ok", "好的", "收到", "1", "嗯", "", "你好！", "…？！", "#私密 取消",
                     "Task ID foo Dispatch ID bar"):
            self.assertFalse(filter_and_format_turns([("", "user", text)], "codex", "")[2], text)

    def test_incremental_corrections(self):
        for change in ("取消发布", "这个任务还没完成"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                v = VaultPaths.from_dir(tmp)
                path = v.root / "trial.jsonl"
                path.write_text(row("昨天决定发布", day=21))
                w = v.state_dir / "working.json"
                archive = v.state_dir / "working_archive.jsonl"

                def provider(op, quote):
                    op.update(source_id="codex:trial", evidence_spans=[dict(turn_idx=0, quote=quote)])
                    return ScriptedLLMProvider([json.dumps(dict(working_ops=[op], memory_candidates=[])),
                                                '{"verdict":"SUPPORTED"}'])

                new = dict(op="upsert", section="mainlines", topic="发布任务", summary="等待发布")
                self.assertTrue(nightly(v, path, provider(new, "昨天决定发布"))["ok"])
                iid = json.loads(w.read_text())["items"][0]["item_id"]
                with path.open("a") as f:
                    f.write(row(change))
                op = dict(op="resolve", item_id=iid, resolution_note="取消发布")
                model = provider(op, change)
                self.assertTrue(nightly(v, path, model)["ok"])
                self.assertIn(change, model.calls[0][-1]["content"])
                self.assertEqual(archive.exists(), change == "取消发布")
                self.assertEqual("等待发布" in v.working_md.read_text(), change != "取消发布")
                for text in ("ok", "#私密 特殊占位"):
                    with path.open("a") as f:
                        f.write(row(text))
                    quiet = ScriptedLLMProvider()
                    self.assertTrue(nightly(v, path, quiet)["skipped"])
                    self.assertFalse(quiet.calls)
                with closing(sqlite3.connect(v.runtime_db)) as db:
                    self.assertEqual(db.execute("select last_line from cursors").fetchone(), (4,))
                    self.assertNotIn("特殊占位", str(db.execute("select * from runs").fetchall()))
