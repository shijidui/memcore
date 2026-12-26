import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memcore.config import VaultPaths
from memcore.ops.forget_undo import forget_memory
from memcore.retrieval import pipeline as p
from memcore.retrieval.recall_core import run_session_hook_recall
from memcore.storage.index_db import sync_index_db

BENCH = Path(__file__).parents[1] / 'benchmarks'
UNKNOWN = ['ChronosKV 的员工食堂周五有几种甜点', 'ChronosKV 的办公室窗帘是什么颜色', 'ChronosKV 的品牌吉祥物叫什么名字']


class RetrievalChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        shutil.copytree(BENCH / 'demo_vault', self.v.root, dirs_exist_ok=True)
        sync_index_db(self.v, use_daemon=False)

    def query(self, query, **kwargs):
        return p.retrieve_v4(query, self.v.root, env={}, **kwargs)['hits']

    def turn(self, query, ts):
        return p.run_session_hook_recall_v4('test', query, profile_dir=self.v.root,
                                            use_daemon=False, now_ts=ts, env={})

    def row(self, sql):
        db = sqlite3.connect(self.v.runtime_db)
        try:
            return db.execute(sql).fetchone()
        finally:
            db.close()

    def test_offline_evidence(self):
        cases = json.loads((BENCH / 'retrieval_bench.json').read_text())['q1_positive']
        missed = []
        for c in cases:
            hits = self.query(c['query'], use_daemon=False, workspace_paths=[c['cwd']],
                              sliding_entities=c.get('sliding_entities', []))
            if not set(c['expect_ids']).intersection(h['mem_id'] for h in hits):
                missed.append(c['name'])
            self.assertFalse(set(c.get('forbid_types', [])).intersection(h['memory_type'] for h in hits))
        self.assertLessEqual(set(missed), {'sliding_entity_carryover_chronoskv'})
        for query in UNKNOWN:
            self.assertEqual(self.query(query, use_daemon=False), [])
        self.assertTrue(self.query('ChronosKV 项目整体进展', use_daemon=False))

    def test_cached_and_partial_visibility(self):
        q = 'ChronosKV 的 WalSegment 写盘校验怎么规定的'
        first = self.query(q, use_daemon=False)[0]
        mid = first['mem_id']
        db = sqlite3.connect(self.v.index_db)
        db.execute("UPDATE chunks SET vec=zeroblob(4),dim=1 WHERE mem_id=?", (mid,))
        db.commit()
        db.close()
        with patch.object(p, 'retrieve_via_daemon', return_value={'candidates': [first]}) as rpc:
            self.assertEqual(self.query(q)[0]['mem_id'], mid)
            for query in UNKNOWN:
                self.assertFalse(self.query(query))
            for key, value in [('text', 'stale'), ('entity_ids', []), ('memory_type', 'fact')]:
                rpc.return_value = {'candidates': [dict(first, **{key: value})]}
                self.assertNotIn(mid, [h['mem_id'] for h in self.query(q)])
            rpc.return_value = {'candidates': []}
            self.assertNotIn(mid, [h['mem_id'] for h in self.query(q)])
            rpc.return_value = {'candidates': [first]}
            pending = self.v.index_dir / 'pending_batch.json'
            pending.write_text('{}')
            self.assertFalse(self.query(q))
            pending.unlink()
            self.v.ssot_rev_file.write_text('1')
            self.assertFalse(self.query(q))
            self.v.ssot_rev_file.unlink()
            forget_memory(self.v, mid, use_daemon=False)
            self.assertNotIn(mid, [h['mem_id'] for h in self.query(q)])
            (self.v.state_dir / 'entities.json').unlink()
            cached = dict(first, vec_sim=0.99)
            with patch('memcore.retrieval.recall_core.search_via_daemon',
                       return_value={'total_chunks': 1, 'candidates': [cached]}) as search:
                block = run_session_hook_recall('legacy', '我之前规定的' + q,
                                                profile_dir=self.v.root, use_daemon=True, env={})
                search.assert_called_once()
                self.assertNotIn(first['title'], block)

    def test_shown_only(self):
        hits = [dict(mem_id=str(i), text=str(i)+'字'*259, section='样本', doc_date='2026-12-22',
                     fused=1.0) for i in range(3)]

        def retrieve(**kw):
            return dict(hits=[h for h in hits if h['mem_id'] not in kw['exclude_ids']],
                        policy_ctx=None, mode='hybrid_v4', skip_reason='', policy_pruned=0, rerank_ms=0)

        with patch.object(p, 'retrieve_v4', side_effect=retrieve):
            first = self.turn('我上次提过哪些相关细节', 10)
            self.assertEqual(first.count('· 样本'), 2)
            self.assertEqual(set(json.loads(self.row('SELECT injected_window_json FROM hook_dedup')[0])), {'0','1'})
            self.assertEqual(self.row('SELECT hit_count,hit_ids FROM recall_logs'), (2,'0,1'))
            self.assertIn('2字', self.turn('能补充一下之前的细节吗', 20))
        self.assertEqual(p.render_recall_block(hits, 10), ('', []))
        fact = '长'*170 + '仅在2026-12-22不得覆盖' + '长'*170
        out = p.format_hit_preserving_inference(dict(fact=fact, inference='推测'*300))
        self.assertIn('仅在2026-12-22不得覆盖', out)
        self.assertIn('｜推断', out)
        self.assertLessEqual(len(out), 260)

    def test_anchor_lifetime(self):
        sql = 'SELECT topic_anchor,updated_at,sliding_entities_json FROM hook_dedup'
        self.turn('我之前在 ChronosKV 的联系方式 alice@example.org', 10)
        old = self.row(sql)
        self.assertNotIn('alice@example.org', old[0])
        self.assertIn('ChronosKV', old[0])
        self.turn('#私密 我想讨论新的项目', 20)
        self.assertEqual(self.row(sql), old)
        self.turn('这个后来怎么样了呢', 90000)
        current = self.row(sql)
        self.assertNotIn('ChronosKV', current[0]+current[2])
        self.assertEqual(current[1], 90000)
