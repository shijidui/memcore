"""Host-independent transport, ACL and command-chain tests with isolated vaults."""
from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import memcore
from memcore.config import MODEL_TAG, VaultPaths
from memcore.ops.nightly import acquire_single_instance_lock, run_nightly
from memcore.ops.schedule import should_run_hourly_check
from memcore.platform import fs_acl, ipc, locks
from memcore.retrieval.client import daemon_rpc, embed_via_daemon, health_via_daemon
from memcore.retrieval.daemon import EmbedServer
from memcore.retrieval.daemon_engine import ChunkMatrixCache, Embedder
from memcore.retrieval.pipeline import retrieve_v4
from memcore.storage.index_db import sync_index_db
from memcore.storage.locks import VaultLockTimeoutError, VaultWriteLock
from memcore.storage.runtime_db import open_runtime_db

QUERY = "我之前确定压测必须运行第几轮"


class OfflineEncoder:
    """Only for model-free CI. Transport, index, policy, recall and scheduling stay real."""
    dim, model_tag, model_fingerprint = 2, MODEL_TAG, "fixture"

    def embed(self, texts, is_query=False):
        return [[1., 0.] for _ in texts]

    def embed_array(self, texts, is_query=False):
        import numpy as np
        return np.array(self.embed(texts), dtype=np.float32)


class PlatformTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ipc.temp_ipc_dir())
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(tmp.name)
        self.v.index_dir.mkdir()
        self.sock = self.v.sock_path

    def compete(self):
        with VaultWriteLock(self.v.write_lock_file):
            with self.assertRaises(VaultLockTimeoutError):
                VaultWriteLock(self.v.write_lock_file, timeout=.025).acquire()
        with VaultWriteLock(self.v.write_lock_file, timeout=0):
            pass

    def test_lock_lifetime(self):
        self.compete()
        path = self.v.index_dir / "nightly.lock"
        for _ in range(2):
            fd = acquire_single_instance_lock(path)
            self.assertIsNotNone(fd)
            try:
                self.assertIsNone(acquire_single_instance_lock(path))
            finally:
                locks.release_lock(fd)
        path.unlink()
        with patch.object(locks, "_lock", side_effect=OSError(errno.EIO, "fixture")), \
                patch.object(os, "close", wraps=os.close) as close:
            with self.assertRaises(OSError):
                locks.acquire_exclusive(path)
            close.assert_called_once()

    def test_windows_first_byte(self):
        from unittest.mock import Mock
        crt = Mock()
        with patch.dict(sys.modules, {"msvcrt": crt}), \
                patch.object(os, "name", "nt"), patch.object(os, "lseek") as seek:
            locks._lock(12)
            locks._lock(12, unlock=True)
        self.assertEqual(seek.call_count, 2)
        seek.assert_called_with(12, 0, os.SEEK_SET)
        self.assertEqual([c.args for c in crt.locking.call_args_list],
                         [(12, crt.LK_NBLCK, 1), (12, crt.LK_UNLCK, 1)])

    def test_atomic_no_write_on_unverified_acl(self):
        path = self.v.index_dir / "private"
        fs_acl.create_private_file(path, b"prior")

        def reject(temp):
            self.assertEqual(temp.stat().st_size, 0)
            raise PermissionError("unverified")

        with patch.object(fs_acl, "restrict_private", side_effect=reject):
            with self.assertRaises(PermissionError):
                fs_acl.create_private_file(path, b"next")
        self.assertEqual(path.read_bytes(), b"prior")
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(fs_acl.check_private(path)[0], "PASS")
        if os.name == "posix":
            for mode in (0o400, 0o640, 0o700):
                path.chmod(mode)
                self.assertEqual(fs_acl.check_private(path)[0], "FAIL")

    def test_windows_acl_verification(self):
        sid = "S-1-5-21-1-2-3-1001"
        good = f"O:{sid}D:P(A;;FA;;;{sid})"
        inherited = "O:LAD:AI(A;ID;FA;;;LA)"
        self.assertTrue(fs_acl._exclusive(good, sid, False))
        self.assertTrue(fs_acl._exclusive(good.replace("(A;;", "(A;OICI;"), sid, True))
        self.assertTrue(fs_acl._exclusive("O:LAD:P(A;;FA;;;LA)", sid, False, alias="LA"))
        self.assertTrue(fs_acl._exclusive("O:LAD:PAI(A;OICI;0x1f01ff;;;LA)", sid, True, alias="LA"))
        self.assertFalse(fs_acl._exclusive("O:LAD:P(A;;FA;;;LA)", sid, False))
        self.assertFalse(fs_acl._exclusive(inherited, sid, False, alias="LA"))
        self.assertTrue(fs_acl._exclusive(inherited, sid, False, alias="LA", allow_inherited=True))
        self.assertFalse(fs_acl._exclusive("O:LAD:AI(A;OICIID;FA;;;LA)", sid, True, alias="LA", allow_inherited=True))
        self.assertFalse(fs_acl._exclusive(inherited + "(A;ID;FR;;;WD)", sid, False, alias="LA", allow_inherited=True))
        for bad in ("", good + "(A;;FR;;;WD)", good.replace("D:P", "D:"), good.replace("FA", "FR")):
            self.assertFalse(fs_acl._exclusive(bad, sid, False))
            self.assertFalse(fs_acl._exclusive(bad, sid, False, allow_inherited=True))

    def test_windows_inherited_file_requires_private_parent(self):
        sid = "S-1-5-21-1-2-3-1001"
        wal = self.v.index_dir / "index.sqlite-wal"
        wal.touch()
        sddls = {
            wal: "O:LAD:AI(A;ID;FA;;;LA)",
            self.v.index_dir: "O:LAD:P(A;OICI;FA;;;LA)",
        }
        with patch.object(fs_acl, "os", SimpleNamespace(name="nt")), \
                patch.object(fs_acl, "_user_sid", return_value=sid), \
                patch.object(fs_acl, "_canonical_principal", return_value="LA"), \
                patch.object(fs_acl, "_windows_descriptor", side_effect=lambda p: sddls[p]):
            self.assertEqual(fs_acl.check_private(wal)[0], "FAIL")
            self.assertEqual(fs_acl.check_private(wal, allow_inherited_from_private_parent=True)[0], "PASS")
            sddls[self.v.index_dir] = "O:LAD:AI(A;OICIID;FA;;;LA)"
            self.assertEqual(fs_acl.check_private(wal, allow_inherited_from_private_parent=True)[0], "FAIL")

    def test_windows_enforcement_fails_closed(self):
        sid = "S-1-5-21-1-2-3-1001"
        path = self.v.index_dir / "dummy"
        path.touch()
        with patch.object(fs_acl, "os", SimpleNamespace(name="nt")), \
                patch.object(fs_acl, "_user_sid", return_value=sid), \
                patch.object(fs_acl, "_windows_descriptor") as descriptor, \
                patch.object(fs_acl, "_apply_windows_acl") as apply_acl:
            descriptor.return_value = f"O:{sid}D:P(A;;FA;;;{sid})"
            fs_acl.restrict_private(path)
            apply_acl.assert_called_once_with(path, sid, False)
            descriptor.side_effect = OSError("unavailable")
            self.assertEqual(fs_acl.check_private(path)[0], "WARN")
            with self.assertRaises(PermissionError):
                fs_acl.restrict_private(path)

    @contextmanager
    def running(self, kind, encoder):
        cache = ChunkMatrixCache(self.v.index_db, self.v.index_rev_file, encoder.dim,
                                 encoder.model_tag, encoder.model_fingerprint)
        with EmbedServer(self.sock, encoder, cache, transport=kind) as server:
            thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join(2)
                self.assertFalse(thread.is_alive())

    def check_auth(self, server):
        with socket.create_connection(server.server_address, timeout=2) as client, client.makefile("rb") as f:
            # Subsequent frames on an already authenticated connection must still be checked.
            for fields in ({"auth_token": server.token}, {}, {"auth_token": "wrong"}, {"auth_token": None}):
                client.sendall((json.dumps(dict(op="health", **fields)) + "\n").encode())
                reply = json.loads(f.readline())
                if fields.get("auth_token") == server.token:
                    self.assertTrue(reply["ok"])
                else:
                    self.assertEqual(reply, {"ok": False, "error": "unauthorized"})

    def chain(self, kind):
        self.assertTrue(memcore.__version__)
        self.compete()
        self.v.observations_dir.mkdir()
        (self.v.observations_dir / "2026-12-22.md").write_text(
            "# 观察日志\n\n## 今日样本\n\n1. **压测约定。** 我之前确定压测必须运行第十轮。 "
            "<!-- mem:id=20261222-000001 type=fact -->\n", encoding="utf-8")
        model = os.environ.get("MEMCORE_TEST_MODEL_DIR")
        encoder = Embedder(Path(model)) if model else OfflineEncoder()
        with self.running(kind, encoder) as server:
            path = server.endpoint
            self.assertTrue(ipc.endpoint_exists(self.sock, kind))
            self.assertEqual(fs_acl.check_private(path)[0], "PASS")
            if kind == "tcp":
                self.assertEqual(path, self.v.index_dir / "daemon.endpoint.json")
                self.assertEqual(server.server_address[0], "127.0.0.1")
                self.assertGreater(server.server_address[1], 1023)
                self.check_auth(server)
            else:
                self.assertTrue(path.is_socket())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            health = daemon_rpc({"op": "health"}, self.sock, 2, transport=kind)
            self.assertEqual(health["pid"], os.getpid())
            self.assertEqual(health["version"], memcore.__version__)
            self.assertEqual(health["model_fingerprint"], encoder.model_fingerprint)
            self.assertEqual(len(embed_via_daemon([QUERY], path, timeout=2)[0]), encoder.dim)
            self.assertEqual(sync_index_db(self.v, sock_path=path)["embedded"], 1)
            wal = Path(str(self.v.index_db) + "-wal")
            self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)
            result = retrieve_v4(QUERY, profile_dir=self.v.root, sock_path=path, timeout=2, env={})
            self.assertEqual(result["mode"], "hybrid_v4")
            self.assertEqual(result["hits"][0]["mem_id"], "20261222-000001")
        self.assertFalse(ipc.endpoint_exists(self.sock, kind))

        with closing(open_runtime_db(self.v.runtime_db)) as db, db:
            db.execute("INSERT INTO runs(run_at,status) VALUES ('2026-12-22 10:00:00','ok')")
        due = datetime(2026, 12, 22, 23, 30)
        self.assertFalse(should_run_hourly_check(self.v, due.replace(minute=29))[0])
        self.assertTrue(should_run_hourly_check(self.v, due)[0])
        before = self.v.runtime_db.read_bytes()
        result = run_nightly(self.v.root, now_dt=due, hourly_check=True, dry_run=True, sources="")
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(self.v.runtime_db.read_bytes(), before)

    @unittest.skipUnless(os.name == "posix", "Unix domain sockets")
    def test_unix_chain(self):
        self.chain("unix")

    def test_tcp_chain(self):
        self.chain("tcp")

    def test_dead_endpoint_pid(self):
        path = ipc.endpoint_path(self.sock, "tcp")
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", "pass"]) as child:
            self.assertEqual(child.wait(timeout=10), 0)
        data = dict(host=ipc.LOOPBACK, port=12345, token="a" * 64, pid=child.pid)
        fs_acl.create_private_file(path, json.dumps(data).encode())
        with patch.object(socket, "socket", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "^invalid or stale endpoint$"):
                ipc._read_endpoint(path)
            self.assertIsNone(health_via_daemon(path))
            if os.name == "posix":
                with patch.object(os, "kill", side_effect=PermissionError), self.assertRaises(PermissionError):
                    ipc._read_endpoint(path)

    def test_tcp_restart_and_stale_endpoint(self):
        path = ipc.endpoint_path(self.sock, "tcp")
        with self.running("tcp", OfflineEncoder()) as first:
            prior = json.loads(path.read_bytes())
            self.assertEqual(set(prior), {"host", "port", "token", "pid"})
            with self.assertRaises(OSError):
                with self.running("tcp", OfflineEncoder()):
                    self.fail("duplicate listener")
            self.assertTrue(first.owns_endpoint())
        for field in (dict(host="192.0.2.2"), dict(pid=-1), dict(port=22)):
            fs_acl.create_private_file(path, json.dumps({**prior, **field}).encode())
            with patch.object(socket, "socket", side_effect=AssertionError):
                self.assertIsNone(health_via_daemon(path))
        fs_acl.create_private_file(path, b"broken")
        with self.running("tcp", OfflineEncoder()) as second:
            self.assertTrue(second.token != prior["token"])
            self.assertTrue(health_via_daemon(path)["ok"])
            fs_acl.create_private_file(path, b"replacement")
            self.assertFalse(second.owns_endpoint())
        self.assertEqual(path.read_bytes(), b"replacement")
