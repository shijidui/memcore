"""Cooperative file locks. Never unlink the lock file while other writers may wait."""
from __future__ import annotations

import errno
import os
import time
from pathlib import Path


def _lock(fd: int, unlock: bool = False) -> None:
    if os.name == "nt":
        import msvcrt
        # The CRT permits locking beyond EOF, including on an empty new file.
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire_exclusive(path: Path, timeout: float = 0, poll_interval: float = .02) -> int | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    acquired = False
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock(fd)
                acquired = True
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(remaining, max(.002, poll_interval)))
    finally:
        if not acquired:
            os.close(fd)


def release_lock(fd: int) -> None:
    try:
        _lock(fd, unlock=True)
    finally:
        os.close(fd)


def acquire_single_instance_lock(lock_path: Path) -> int | None:
    fd = acquire_exclusive(lock_path)
    if fd is None:
        return None
    try:
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.ftruncate(fd, os.lseek(fd, 0, os.SEEK_CUR))
        return fd
    except BaseException:
        release_lock(fd)
        raise
