"""Scale invariants on isolated Markdown and SQLite fixtures."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from memcore.config import VaultPaths
from memcore.storage.batch import manifest
from memcore.storage.crash_protocol import FourStepCommitter
from memcore.storage.index_db import sync_index_db

HEADER = "## 今日样本\n"


def line(mid, status="active"):
    return f"1. **Relay** depot {mid} <!-- mem:id={mid} type=fact ent=station,hub status={status} -->\n"


class ScaleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = VaultPaths.from_dir(Path(tmp.name))
        self.p.observations_dir.mkdir()
        self.day = self.p.observations_dir / "2026-12-01.md"
        self.day.write_text(HEADER + line("a"))

    def sync(self):
        return sync_index_db(self.p, use_daemon=False, ssot_rev=0)

    def test_duplicate_before_prepare(self):
        self.sync()
        p = self.p
        p.state_dir.mkdir(exist_ok=True)
        p.ssot_rev_file.write_text("0\n")
        p.profile_md.write_text("old")
        second = self.day.with_name("2026-12-02.md")
        committer = FourStepCommitter(p, use_daemon=False)
        for path in (self.day, second):
            with self.assertRaisesRegex(ValueError, "Duplicate mem_id"):
                committer.commit({path: HEADER + (line("a") if path == self.day else "") + line("a", "expired")})
            self.assertFalse(second.exists())
            self.assertEqual(self.day.read_text(), HEADER + line("a"))
        second.write_text(HEADER + line("a", "retracted"))
        with self.assertRaisesRegex(ValueError, "Duplicate mem_id"):
            committer.commit({p.profile_md: "new"})
        with self.assertRaisesRegex(ValueError, "Duplicate mem_id"):
            self.sync()
        self.assertEqual(p.profile_md.read_text(), "old")
        self.assertEqual(p.ssot_rev_file.read_text(), "0\n")
        self.assertFalse(manifest(p).exists())
        from memcore.doctor import check_sqlite_index
        status, message = check_sqlite_index(p)
        self.assertEqual(status, "FAIL")
        self.assertIn(self.day.name, message)
        self.assertIn(second.name, message)

    def test_sync_repairs(self):
        self.sync()
        self.assertFalse(self.sync()["mutated"])
        with closing(sqlite3.connect(self.p.index_db)) as db:
            for sql, count in [
                ("INSERT INTO chunks_fts SELECT * FROM chunks_fts", "1"),
                ("INSERT INTO chunks_fts VALUES ('orphan','','')", "1"),
                ("DELETE FROM meta WHERE key='unembedded_active_count'", "1"),
                ("UPDATE chunks SET dim=2, vec=zeroblob(8)", "0"),
                ("UPDATE chunks SET vec=zeroblob(7)", "1"),
                ("UPDATE meta SET value='0' WHERE key='unembedded_active_count'", "1"),
            ]:
                db.execute(sql)
                db.commit()
                self.assertTrue(self.sync()["mutated"])
                self.assertEqual(db.execute("SELECT mem_id FROM chunks_fts").fetchall(), [("a",)])
                self.assertEqual(dict(db.execute("SELECT * FROM meta"))["unembedded_active_count"], count)
                wal = Path(str(self.p.index_db) + "-wal")
                self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)

    def test_policy_differential(self):
        import random
        import numpy as np
        from unittest.mock import Mock
        from memcore.retrieval.daemon_index import CacheSnapshot, build_allowed_mask, entity_top_k
        from memcore.retrieval.daemon_retrieve import run_daemon_retrieve
        from memcore.retrieval.policy import PolicyContext, TYPE_HALF_LIFE_DAYS, evaluate_candidate_policy

        rng = random.Random(731029)
        kinds = [*TYPE_HALF_LIFE_DAYS, "unknown", " FACT ", ""]
        entities = ("query", "cwd", "slide")
        rows = [
            dict(mem_id=str(i), memory_type=rng.choice(kinds), doc_date="2026-12-01",
                 entity_ids=rng.sample(entities, rng.randrange(4)), searchable_text=rng.choice((*entities, "")))
            for i in range(321)
        ]
        snapshot = CacheSnapshot.build(np.ones((len(rows), 2), dtype=np.float32), rows)
        registry = Mock()
        registry.match_text.side_effect = lambda text: (text,)
        for i in range(64):
            q, c, s = [(e,) if i & (1 << j) else () for j, e in enumerate(entities)]
            ctx = PolicyContext(bool(i & 8), bool(i & 16), q, c, s, q+c+s)
            excluded = set(rng.sample(list(snapshot.id_to_idx), i)) | {"absent"}
            mask, pruned = build_allowed_mask(snapshot, ctx, registry, excluded)
            expected = [
                row["mem_id"] not in excluded and evaluate_candidate_policy(
                    row["memory_type"], row["entity_ids"], row["doc_date"], ctx,
                    row["searchable_text"], registry).allowed for row in rows
            ]
            self.assertEqual(mask.tolist(), expected)
            self.assertEqual(pruned, len(rows) - i - sum(expected))
            ids = entity_top_k(snapshot, mask, np.ones(len(rows)), {}, ctx, registry)
            active = set(q+s if ctx.has_personal_or_decision else q+c+s)
            routed = [
                j for j, row in enumerate(rows) if expected[j] and (
                    active.intersection(row["entity_ids"]) or
                    (row["memory_type"] == "legacy_untyped" and row["searchable_text"] in active))
            ]
            self.assertEqual(ids, sorted(routed, key=str)[:30])
        reranker = Mock()
        result = run_daemon_retrieve(snapshot.matrix, rows, snapshot.id_to_idx, "", np.ones(2), {},
                                     PolicyContext(False, False, (), (), (), ()), reranker=reranker)
        self.assertEqual(result["rerank_ms"], 0.0)
        self.assertEqual(result["policy_pruned"], len(rows))
        reranker.score.assert_not_called()

    def test_load_and_recover(self):
        from memcore.retrieval.daemon_engine import ChunkMatrixCache
        from memcore.retrieval.daemon_index import select_top_k_indices
        import numpy as np
        self.day.write_text(HEADER + line("z") + line("a"))
        self.sync()
        p = self.p
        with closing(sqlite3.connect(p.index_db)) as db:
            db.execute("UPDATE chunks SET dim=2, vec=zeroblob(8)")
            db.commit()
        cache = ChunkMatrixCache(p.index_db, p.index_rev_file, 2)
        self.assertEqual(list(cache._snapshot.id_to_idx), ["a", "z"])
        backup = p.index_db.rename(p.index_db.with_suffix(".bak"))
        self.assertEqual(cache.ensure_fresh(), 0)
        self.assertEqual(cache._loaded_rev, -1)
        backup.rename(p.index_db)
        self.assertEqual(cache.ensure_fresh(), 2)
        with closing(sqlite3.connect(p.index_db)) as db:
            db.executescript("""
                DROP TABLE chunks;
                CREATE TABLE chunks(chunk_id,doc_date,section,text,dim,vec);
                INSERT INTO chunks VALUES ('z','','','last',2,zeroblob(8)),
                ('b','','','',2,zeroblob(8)),('a','','','first',2,zeroblob(8));
            """)
        self.assertEqual(cache.ensure_fresh(force=True), 2)
        snap = cache._snapshot
        self.assertEqual([x["mem_id"] for x in snap.meta], ["a", "z"])
        self.assertFalse(snap.matrix.flags.writeable)
        self.assertEqual(snap.matrix.shape, (2, 2))
        rows = [{"mem_id": mid} for mid in "zyxwab"]
        self.assertEqual(select_top_k_indices(np.array([2, 1, 1, 1, 1, 1]), range(6), rows, 3, 1), [0, 4, 5])

    def test_missing_and_fanout(self):
        from unittest.mock import patch
        from memcore.retrieval import pipeline
        from memcore.retrieval.bm25_fallback import fallback_bm25_policy
        from memcore.retrieval.policy import PolicyContext
        from memcore.retrieval.visibility import current_candidates
        p = self.p
        self.day.write_text(HEADER + "".join(line(f"m{i:03}") for i in range(650)))
        self.sync()
        ctx = PolicyContext(False, False, ("station", "hub"), (), (), ("station", "hub"))
        with closing(sqlite3.connect(p.index_db)) as db:
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 500)
            sql = []
            db.set_trace_callback(sql.append)
            rows, _, trace = fallback_bm25_policy(db, {}, ctx, None, set(), query="depot", missing_only=True)
            self.assertEqual(len(trace), 650)
            self.assertEqual(len(current_candidates(p, db, rows)), 650)
            join = next(s for s in sql if "SELECT DISTINCT" in s)
            plan = list(db.execute("EXPLAIN QUERY PLAN " + join))
            self.assertTrue(any("idx_memory_links_entity" in r[-1] for r in plan), plan)
            self.assertNotIn("LIMIT", join)
            batches = [s for s in sql if "FROM chunks WHERE" in s and "mem_id IN" in s]
            self.assertEqual(len(batches), 4)
            for statement in batches:
                plan = list(db.execute("EXPLAIN QUERY PLAN " + statement))
                self.assertTrue(any("mem_id=?" in r[-1] for r in plan), plan)
            lookup = "SELECT value FROM meta WHERE key='unembedded_active_count'"
            meta_plan = list(db.execute("EXPLAIN QUERY PLAN " + lookup))
            self.assertTrue(any("SEARCH meta USING INDEX" in r[-1] for r in meta_plan), meta_plan)
            db.execute("UPDATE chunks SET vec=zeroblob(8),dim=2")
            db.commit()
            self.sync()
            with patch.object(pipeline, "retrieve_via_daemon", return_value={}), patch.object(
                pipeline, "fallback_bm25_policy", wraps=fallback_bm25_policy
            ) as fallback:
                def ask():
                    result = pipeline.retrieve_v4("我之前的 depot 记录", profile_dir=p.root)
                    self.assertEqual(result["mode"], "hybrid_v4")
                ask()
                fallback.assert_not_called()
                db.execute("DELETE FROM meta WHERE key='unembedded_active_count'")
                db.commit()
                ask()
                self.assertTrue(fallback.call_args.kwargs["missing_only"])
                db.execute("UPDATE chunks SET vec=NULL WHERE mem_id='m649'")
                db.commit()
                self.sync()
                ask()
                self.assertEqual(fallback.call_count, 2)
            rows, _, _ = fallback_bm25_policy(db, {}, ctx, None, set(), query="depot", missing_only=True)
            self.assertEqual([r["mem_id"] for r in rows], ["m649"])

    def test_view_rechecks_source(self):
        from unittest.mock import patch
        from memcore.mcp import views
        hit = dict(mem_id="a", evidence_tier="anchor", memory_type="fact", entity_ids=["station", "hub"])
        with patch.object(views, "retrieve_v4", return_value={"hits": [hit]}):
            self.assertEqual(len(views.search(self.p, "relay")["hits"]), 1)
            for old, new in [("type=fact", "type=milestone"), ("station", "another"), ("active", "expired")]:
                self.day.write_text(HEADER + line("a").replace(old, new))
                self.assertFalse(views.search(self.p, "relay")["hits"])
            self.day.write_text(HEADER + line("a"))
            self.day.with_name("other.md").write_text(HEADER + line("a", "expired"))
            self.assertFalse(views.search(self.p, "relay")["hits"])

    def test_many_replacements(self):
        from memcore.retrieval.bm25_fallback import with_replacements
        from memcore.retrieval.policy import PolicyContext
        ids = [f"m{i:03}" for i in range(605)]
        self.day.write_text(HEADER + "".join(line(mid) + line("old" + mid, "superseded").replace(
            "status=superseded", f"status=superseded by={mid}") for mid in ids))
        self.sync()
        scope = ("station", "hub", *ids)
        ctx = PolicyContext(False, False, scope, (), (), scope)
        with closing(sqlite3.connect(self.p.index_db)) as db:
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 500)
            hits = with_replacements(self.p, db, [], "弃用", ctx, None, set(), 605)
            self.assertEqual([r["mem_id"] for r in hits], ids)

    def test_legacy_generated_ids_and_multiline(self):
        from memcore.mcp.views import _observations
        self.day.write_text(HEADER + "1. note\n2. note\n3. **Multi**\n continued <!-- mem:id=multi -->\n")
        rows = list(_observations(self.p))
        self.assertEqual(len(rows), 3)
        for row in rows:
            filtered = [c for c in _observations(self.p, {row.mem_id}) if c.mem_id == row.mem_id]
            self.assertEqual(filtered, [row])

    def test_literal_file_prefilter(self):
        from unittest.mock import patch
        from memcore.storage import obs_parser

        def ids(text, wanted):
            rows = obs_parser.parse_observation_text(text, "x.md", "x", True, wanted_ids=wanted)
            return [row.mem_id for row in rows]

        with patch.object(obs_parser, "observation_entries", wraps=obs_parser.observation_entries) as parse:
            self.assertEqual(ids(HEADER + line("other"), {"absent", "missing"}), [])
            parse.assert_not_called()
        # Only the joined entry contains the requested literal.
        for sep in ("\r\n", "\x85", "\u2028", "\u2029"):
            text = HEADER + f'1. fact <!-- mem:id="one{sep}  two" -->'
            self.assertEqual(ids(text, {"one two"}), ["one two"])
        legacy = "x.md#0967115f2813"
        self.assertEqual(ids(HEADER + "1. same\n2. same", {legacy + "-2"}), [legacy, legacy + "-2"])
        self.assertEqual(ids(HEADER + line("other"), set()), ["other"])
        # A heading or orphan is not an entry. Body and prefix matches still count.
        text = "## 今日样本 X\nX\n1. X <!-- mem:id=y -->\n2. ok <!-- mem:id=X1 -->"
        self.assertEqual(ids(text, frozenset({"X", "absent"})), ["y", "X1"])

    def test_source_recheck_preserves_rank_and_scores(self):
        from unittest.mock import patch
        from memcore.mcp import views

        self.day.write_text(HEADER + line("a") + line("b") + line("c") + line("d"))
        hits = [dict(mem_id=mid, evidence_tier="anchor", fused=score)
                for mid, score in zip("dcba", (0.9, 0.8, 0.7, 0.6))]
        with patch.object(views, "retrieve_v4", return_value={"hits": hits}):
            def scores():
                rows = views.search(self.p, "relay", top_k=4)["hits"]
                return [(r["mem_id"], r["fused"]) for r in rows]

            self.assertEqual(scores(), [("d", 0.9), ("c", 0.8), ("b", 0.7), ("a", 0.6)])
            self.day.write_text(HEADER + line("a") + line("b") + line("c", "retracted") + line("d") + line("b"))
            self.assertEqual(scores(), [("d", 0.9), ("a", 0.6)])
            self.day.with_name("older.md").write_text("## 观察中\n- copy\n  <!-- mem:id=d status=retracted -->")
            self.assertEqual(scores(), [("a", 0.6)])
