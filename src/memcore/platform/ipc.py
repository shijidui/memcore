"""Local daemon IPC. Private endpoints do not isolate other processes of the same user."""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

LOOPBACK = "127.0.0.1"
ENDPOINT = "daemon.endpoint.json"


def temp_ipc_dir() -> str:
    import tempfile
    if os.name == "posix" and os.access("/tmp", os.W_OK | os.X_OK):
        return "/tmp"
    return tempfile.gettempdir()


def endpoint_path(sock_path: Path, transport: str | None = None) -> Path:
    if transport is None:
        transport = "tcp" if os.name == "nt" or sock_path.name == ENDPOINT else "unix"
    if transport == "tcp":
        return sock_path.with_name(ENDPOINT)
    if transport == "unix" and os.name == "posix" and sock_path.name != ENDPOINT:
        return sock_path
    raise ValueError("unsupported IPC transport or endpoint")


def endpoint_exists(sock_path: Path, transport: str | None = None) -> bool:
    return endpoint_path(sock_path, transport).exists()


def _alive(pid):
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes as c
    api = c.WinDLL("kernel32")
    api.OpenProcess.restype = c.c_void_p
    handle = api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return api.WaitForSingleObject(c.c_void_p(handle), 0) == 258  # WAIT_TIMEOUT
    finally:
        api.CloseHandle(c.c_void_p(handle))


def _read_endpoint(path):
    from memcore.platform.fs_acl import check_private
    if not path.is_file() or path.stat().st_size > 4096 or check_private(path)[0] != "PASS":
        raise PermissionError("unverified endpoint")
    with path.open("rb") as f:
        data = json.loads(f.read(4096))
    port, token = data["port"], data["token"]
    if (data["host"] != LOOPBACK or type(port) is not int or not 1024 <= port <= 65535
            or not isinstance(token, str) or not token.isascii() or len(token) != 64
            or not _alive(data["pid"])):
        raise ValueError("invalid or stale endpoint")
    return (LOOPBACK, port), token


def exchange(sock_path, request, timeout, transport=None):
    path = endpoint_path(sock_path, transport)
    if not path.exists():
        return None
    if path.name == ENDPOINT:
        address, token = _read_endpoint(path)
        request = dict(request, auth_token=token)
        family = socket.AF_INET
    else:
        address, family = str(path), socket.AF_UNIX
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(address)
        sock.sendall((json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline())
    return response if isinstance(response, dict) else None


class LocalServerMixin:
    """One published endpoint per vault. The lock also serializes stale-file recovery."""
    daemon_threads = True
    token = None
    _lock_fd = None
    _inode = None

    def __init__(self, sock_path, handler, transport=None):
        # Client Hooks never need to import socketserver, lock or ACL setup code.
        from memcore.platform.fs_acl import create_private_file, restrict_private
        from memcore.platform.locks import acquire_exclusive
        path = self.endpoint = endpoint_path(sock_path, transport)
        tcp = path.name == ENDPOINT
        self.address_family = socket.AF_INET if tcp else socket.AF_UNIX
        address = (LOOPBACK, 0) if tcp else str(path)
        self._lock_fd = acquire_exclusive(path.with_suffix(path.suffix + ".lock"))
        if self._lock_fd is None:
            raise OSError("daemon already running")
        try:
            if tcp:
                import secrets
                self.token = secrets.token_hex(32)
                path.unlink(missing_ok=True)
            elif path.is_socket():
                # Legacy daemons have no instance lock.
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.settimeout(.2)
                    try:
                        probe.connect(address)
                    except ConnectionRefusedError:
                        path.unlink()
                    else:
                        raise OSError("daemon already listening")
            super().__init__(address, handler, bind_and_activate=False)
            self.server_bind()
            if not tcp:
                self._inode = path.stat().st_ino
                restrict_private(path)
            self.server_activate()
            if tcp:
                host, port = self.server_address
                data = dict(host=host, port=port, token=self.token, pid=os.getpid())
                create_private_file(path, json.dumps(data).encode())
                self._inode = path.stat().st_ino
        except BaseException:
            self.server_close()
            raise

    def authorized(self, request):
        if self.token is None:
            return True
        import hmac
        provided = request.get("auth_token") if isinstance(request, dict) else None
        return isinstance(provided, str) and provided.isascii() and hmac.compare_digest(provided, self.token)

    def owns_endpoint(self):
        try:
            if self._inode is None or self.endpoint.lstat().st_ino != self._inode:
                return False
            if self.token is not None:
                return _read_endpoint(self.endpoint) == (self.server_address, self.token)
            return True
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return False

    def server_close(self):
        try:
            if hasattr(self, "socket"):
                super().server_close()
            if self.owns_endpoint():
                self.endpoint.unlink(missing_ok=True)
        finally:
            self._inode = None
            if self._lock_fd is not None:
                from memcore.platform.locks import release_lock
                fd, self._lock_fd = self._lock_fd, None
                release_lock(fd)
