"""Source validation on isolated synthetic vaults."""
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from memcore.config import VaultPaths
from memcore.retrieval import pipeline, visibility
from memcore.storage import obs_parser
from memcore.storage.batch import manifest
from memcore.storage.index_db import sync_index_db

HEADER = '## 今日样本\n'
Q = '我之前记录的 Glassport relay ticket 是什么？'
A = '1. **Alpha** Glassport relay ticket RJ41. → blue｜推断 <!-- mem:id=a type=fact src=agy:foo@L1-L2 ent=x status=active -->\n'
B = '2. **Beta** Glassport relay ticket RJ62. <!-- mem:id=b type=fact src=agy:bar@L8-L8 ent=y -->\n'
C = '1. **Gamma** Glassport relay ticket RJ73. <!-- mem:id=c type=fact -->\n'

class Source(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = v = VaultPaths.from_dir(tmp.name)
        v.observations_dir.mkdir()
        v.state_dir.mkdir()
        (v.state_dir/'entities.json').write_text('{"entities":[]}')
        self.p = v.observations_dir/'2026-12-25.md'
        self.other = v.observations_dir/'2026-12-26.md'
        self.p.write_text(HEADER+A+B)
        self.other.write_text(HEADER+C)
        self.sync()
        self.hits = self.retrieve()
        self.assertEqual({h['mem_id'] for h in self.hits},set('abc'))

    def sync(self):
        sync_index_db(self.v,use_daemon=False,ssot_rev=0)

    def retrieve(self, k=3):
        return pipeline.retrieve_v4(Q,profile_dir=self.v.root,top_k=k,use_daemon=False,env={})['hits']

    def check(self, ids, hits=None):
        with closing(sqlite3.connect(self.v.index_db)) as db:
            kept = visibility.verified_hook_hits(self.v,db,self.hits if hits is None else hits)
        self.assertEqual([h['mem_id'] for h in kept], [h['mem_id'] for h in self.hits if h['mem_id'] in ids])

    def test_same_revision_and_stat_via_root_alias(self):
        alias = self.v.root / "alias"
        alias.symlink_to(self.v.root, target_is_directory=True)
        self.v.ssot_rev_file.write_text("0")
        rev = self.v.ssot_rev_file.read_bytes()
        before = self.p.stat()
        for new, ids in [("RJ41", "abc"), ("RJ42", "bc")]:
            self.p.write_text(HEADER + A.replace("RJ41", new) + B)
            os.utime(self.p, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(before.st_size, self.p.stat().st_size)
            self.assertEqual(rev, self.v.ssot_rev_file.read_bytes())
            result = pipeline.retrieve_v4(Q, profile_dir=alias, use_daemon=False, env={})
            self.assertCountEqual([h["mem_id"] for h in result["hits"]], ids)

    def test_one_drift_keeps_siblings(self):
        for old,new in [('RJ41','RJ47'),('Alpha','ALPHA'),('blue','red'),('id=a','id=aa'),
                        ('type=fact','type=lifestyle'),('ent=x','ent=z'),('L1-L2','L1-L3'),
                        ('agy:foo','agy:fog'),('status=active','status=retracted'),
                        ('status=active','status=expired'),('status=active','status=superseded by=b'),
                        ('status=active','status=unknown'),('status=active','status='),
                        ('status=active','status=retracted status=active'),('status=active','status=active at=2020-01-01'),
                        ('status=active','status = retracted'),('status=active','id=aa id=a'),
                        ('-->',''),('1. ','- '),('-->', '--> <!-- expired: then -->')]:
            with self.subTest(change=old+new):
                self.p.write_text(HEADER+A.replace(old,new)+B)
                self.check('bc')
        self.p.write_text(HEADER+A+B)
        self.check('abc')

    def test_id_collision_inactive_or_identical(self):
        for extra in (A,A.replace('active','retracted'),'3. <!-- mem:id=a status=retracted -->\n'):
            self.p.write_text(HEADER+A+B+extra)
            self.check('bc')
        self.p.write_text(HEADER+A+B)
        self.other.write_text(HEADER+C+A)
        self.check('bc')

    def test_equal_content_different_ids_and_spans(self):
        twin = A.replace('id=a','id=a1').replace('L1-L2','L3-L4')
        self.p.write_text(HEADER+A+twin+B)
        self.sync()
        # Test both inputs to the verifier independently of MMR's similarity drop.
        a = next(h for h in self.hits if h['mem_id']=='a')
        self.hits.append(dict(a,mem_id='a1',chunk_id='a1'))
        self.check({'a','a1','b','c'})
        self.p.write_text(HEADER+A.replace('L1-L2','L3-L4')+twin+B)
        self.check({'a1','b','c'})
        self.p.write_text(HEADER+A+B)
        self.check({'a','b','c'})

    def test_exact_candidate_fields(self):
        for field in ('doc_date','doc_path','chunk_id','status','fact','title','section','entity_ids',
                      'text','inference','source_span','content_hash','memory_type','valid_until'):
            with self.subTest(field=field):
                self.check('bc',[dict(h,**{field:'wrong'}) if h['mem_id']=='a' else h for h in self.hits])
        with closing(sqlite3.connect(self.v.index_db)) as db:
            db.execute("UPDATE chunks SET source_span='agy:foo@L1-L3' WHERE mem_id='a'")
            db.execute("UPDATE chunks SET doc_path='../outside.md' WHERE mem_id='b'")
            db.commit()
        self.check('c')

    def test_generated_occurrences_and_multiline(self):
        line = '1. Glassport relay\n ticket RJ11.\n'
        self.p.write_text(HEADER+line+line)
        self.sync()
        parsed = obs_parser.parse_observation_file(self.p,include_inactive=True)
        self.assertEqual(parsed[1].mem_id,parsed[0].mem_id+'-2')
        self.hits = [dict(mem_id=c.mem_id,chunk_id=c.mem_id,doc_date=c.doc_date,text=c.text,
                          fact=c.fact,inference=c.inference,memory_type=c.memory_type,entity_ids=[],
                          section=c.section,title=c.title) for c in parsed]
        self.check({c.mem_id for c in parsed})
        self.p.write_text(HEADER+line)
        self.check({parsed[0].mem_id})

    def test_id_token_boundaries(self):
        for tag in ['id=a','id="a"','id=a\t','id="a" ']:
            self.p.write_text(HEADER+A.replace('id=a ','').replace(' -->',' '+tag+'-->')+B)
            self.check('abc')

    def test_missing_relocated_symlink_replaced(self):
        alt = self.p.with_name('2026-12-24.md')
        self.p.rename(alt)
        self.check('c')
        self.p.symlink_to(alt)
        self.check('c')
        self.p.unlink()
        self.p.write_text(HEADER+A.replace('id=a','id=other'))
        self.check('c')
        alt.replace(self.p)
        self.check('abc')
        self.p.write_bytes(b'\xff'+self.p.read_bytes())
        self.check('c')

    def test_io_parse_failure(self):
        for obj,name,exc in [(Path,'open',PermissionError),(obs_parser,'parse_observation_text',ValueError)]:
            orig = getattr(obj,name)
            def read(*args,**kwargs):
                if (name=='open' and args[0]==self.p) or (name!='open' and args[1].endswith(self.p.name)):
                    raise exc('test-canary')
                return orig(*args,**kwargs)
            with patch.object(obj,name,read):
                self.check('c')

    def test_only_selected_sources_once_and_no_glob(self):
        with patch.object(Path,'glob',side_effect=AssertionError), patch.object(
            obs_parser,'parse_observation_text',wraps=obs_parser.parse_observation_text) as read:
            self.assertEqual(len(self.retrieve()),3)
            self.assertCountEqual([a.args[1] for a in read.call_args_list],
                                  ['observations/'+p.name for p in (self.p,self.other)])
            read.reset_mock()
            first = self.retrieve(1)[0]
            self.assertEqual(read.call_count,1)
            self.assertEqual(read.call_args.kwargs['wanted_ids'],{first['mem_id']})

    def test_no_refill_and_no_stale_runtime(self):
        first = self.retrieve(1)[0]
        target = self.v.observations_dir/(first['doc_date']+'.md')
        target.write_text(target.read_text().replace(first['fact'],'synthetic diversion'))
        block = pipeline.run_session_hook_recall_v4('codex:one',Q,top_k=1,profile_dir=self.v.root,use_daemon=False,env={})
        self.assertFalse(block)
        with closing(sqlite3.connect(self.v.runtime_db)) as db:
            self.assertEqual(db.execute('select hit_count,hit_ids,top_fused from recall_logs').fetchone(),(0,'',0.))
            self.assertEqual(db.execute('select injected_ids,injected_window_json from hook_dedup').fetchone(),('','{}'))
            self.assertNotIn(first['fact'],' '.join(db.iterdump()))

    def test_revision_and_pending_batch(self):
        self.v.ssot_rev_file.write_text('1')
        self.check('')
        self.v.ssot_rev_file.write_text('0')
        manifest(self.v).write_text('{}')
        self.check('')

    def test_concurrent_replace_or_write_while_reading(self):
        # The reader holds the old bytes while a concurrent writer updates or replaces the file.
        orig_open, orig_parse = Path.open, obs_parser.parse_observation_text
        for method in ('replace', 'write'):
            ready, done = threading.Event(), threading.Event()
            errors = []
            def writer():
                try:
                    assert ready.wait(5)
                    path = self.p.with_suffix('.new') if method == 'replace' else self.p
                    path.write_text(HEADER + A.replace('RJ41', 'RJ440') + B)
                    if method == 'replace':
                        path.replace(self.p)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    done.set()
            def wait_writer():
                ready.set()
                assert done.wait(5)
            def intercept_open(path, *args, **kwargs):
                stream = orig_open(path, *args, **kwargs)
                if path == self.p and args == ('rb',):
                    read = stream.read
                    def pause():
                        body = read()
                        wait_writer()
                        return body
                    stream.read = pause
                return stream
            def intercept_parse(text, rel_path, *args, **kwargs):
                out = orig_parse(text, rel_path, *args, **kwargs)
                if rel_path.endswith(self.p.name):
                    wait_writer()
                return out
            th = threading.Thread(target=writer)
            th.start()
            try:
                # Windows denies os.replace() onto an open handle; replace after close before recheck.
                if os.name == 'nt' and method == 'replace':
                    ctx = patch.object(obs_parser, 'parse_observation_text', intercept_parse)
                else:
                    ctx = patch.object(Path, 'open', intercept_open)
                with ctx:
                    self.check('c')
            finally:
                th.join(6)
            self.assertEqual(errors, [])
            self.assertTrue(done.is_set())
            self.check('bc')
            self.p.write_text(HEADER + A + B)

    def test_windows_fstat_lstat_divergence_keeps_valid_and_catches_change(self):
        from types import SimpleNamespace
        orig_fstat, orig_lstat = os.fstat, Path.lstat
        def win_fstat(fd):
            st = orig_fstat(fd)
            return SimpleNamespace(st_dev=0, st_ino=0, st_size=st.st_size,
                                   st_mtime_ns=st.st_mtime_ns, st_ctime_ns=st.st_ctime_ns - 10_000_000_000)
        with patch.object(visibility.os, 'name', 'nt'), patch.object(visibility.os, 'fstat', win_fstat):
            self.check('abc')
            # A real concurrent replacement between lstat before open and final lstat must still reject.
            calls = [0]
            def shifted_lstat(path, *args, **kwargs):
                st = orig_lstat(path, *args, **kwargs)
                if path == self.p:
                    calls[0] += 1
                    if calls[0] >= 2:
                        return SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino + 1, st_size=st.st_size,
                                               st_mtime_ns=st.st_mtime_ns, st_ctime_ns=st.st_ctime_ns)
                return st
            with patch.object(Path, 'lstat', shifted_lstat):
                self.check('c')

    def test_mock_hybrid_cached_candidates(self):
        self.p.write_text(HEADER+A.replace('active','expired')+B)
        with patch.object(pipeline,'retrieve_via_daemon',return_value=dict(candidates=self.hits)):
            res = pipeline.retrieve_v4(Q,profile_dir=self.v.root,use_daemon=True,env={})
        self.assertEqual(res['mode'],'hybrid_v4')
        self.assertEqual({h['mem_id'] for h in res['hits']},{'b','c'})

    def test_privacy_intent_and_worker_shortcuts(self):
        with patch.object(obs_parser,'parse_observation_text',side_effect=AssertionError):
            for query,env in [('#私密 '+Q,{}),('How do I sort a Python list?',{}),(Q,{'PERSONAL_MEMORY_SKIP':'1'})]:
                self.assertFalse(pipeline.run_session_hook_recall_v4(
                    'codex:skip',query,env=env,profile_dir=self.v.root,use_daemon=False))

if __name__=='__main__':
    unittest.main(verbosity=2)
