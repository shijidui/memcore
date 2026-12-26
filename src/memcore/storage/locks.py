"""Vault-wide file write mutex and optimistic file snapshot drift guard."""

from __future__ import annotations

import hashlib
import os
from memcore.platform.locks import acquire_exclusive, release_lock
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


class VaultLockTimeoutError(TimeoutError):
    """Raised when VaultWriteLock cannot be acquired within timeout."""


class FileDriftError(RuntimeError):
    """Raised when tracked SSOT files changed externally before commit."""

    def __init__(self, drifted: list[Path]) -> None:
        self.drifted = drifted
        names = ", ".join(str(p) for p in drifted)
        super().__init__(f"External file drift detected before commit: {names}")


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    exists: bool
    mtime_ns: int
    size: int
    sha256: str


def take_file_snapshot(path: Path) -> FileSnapshot:
    """Capture `(exists, mtime_ns, size, sha256)` for a single path."""
    resolved = path.resolve()
    try:
        st = os.stat(resolved)
    except FileNotFoundError:
        return FileSnapshot(path=resolved, exists=False, mtime_ns=0, size=0, sha256="")

    digest = hashlib.sha256()
    with open(resolved, "rb") as f:
        while True:
            block = f.read(65536)
            if not block:
                break
            digest.update(block)
    return FileSnapshot(
        path=resolved,
        exists=True,
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
        sha256=digest.hexdigest(),
    )


class FileSnapshotGuard:
    """Optimistic concurrency guard: record snapshots before slow work, verify under lock."""

    def __init__(self, paths: Iterable[Path] = (), *, observations: Path | None = None) -> None:
        self._observations = observations
        self._members = self._observation_paths()
        self._snapshots: dict[Path, FileSnapshot] = {}
        for p in (*paths, *self._members):
            self.record(p)

    def _observation_paths(self) -> set[Path]:
        if self._observations is None:
            return set()
        return set(self._observations.glob("*.md"))

    def record(self, path: Path) -> FileSnapshot:
        snap = take_file_snapshot(path)
        self._snapshots[snap.path] = snap
        return snap

    @property
    def snapshots(self) -> dict[Path, FileSnapshot]:
        return dict(self._snapshots)

    def drifted_paths(self) -> list[Path]:
        drifted: list[Path] = []
        for p, old in self._snapshots.items():
            cur = take_file_snapshot(p)
            if cur.exists != old.exists or cur.sha256 != old.sha256 or cur.mtime_ns != old.mtime_ns:
                drifted.append(p)
        return sorted(set(drifted) | (self._members ^ self._observation_paths()))

    def assert_clean(self, writes: dict[Path, str] | None = None) -> None:
        drifted = self.drifted_paths()
        if drifted:
            raise FileDriftError(drifted)


class VaultWriteLock:
    """Process-safe exclusive file mutex for `.index/vault_write.lock`."""

    def __init__(
        self,
        lock_path: Path,
        timeout: float = 2.0,
        poll_interval: float = 0.02,
    ) -> None:
        self.lock_path = lock_path
        self.timeout = max(0.0, float(timeout))
        self.poll_interval = max(0.002, float(poll_interval))
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self._fd = acquire_exclusive(self.lock_path, self.timeout, self.poll_interval)
        if self._fd is None:
            raise VaultLockTimeoutError(f"Timed out after {self.timeout:.2f}s waiting for {self.lock_path}")

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        release_lock(fd)

    def __enter__(self) -> VaultWriteLock:
        self.acquire()
        return self

    def __exit__(self, _exc_type: object, _exc_val: object, _exc_tb: object) -> None:
        self.release()
