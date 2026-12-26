"""Inspect the package actually imported, without overriding Python's search path."""
import os
import re
import shutil
import subprocess
import warnings
from pathlib import Path

import memcore

PACKAGE_PARENT = str(Path(memcore.__file__).resolve().parents[1])
# Windows subprocesses need SystemRoot for system DLLs. Keep HOME and provider settings isolated.
PYTHON_ENV = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ}
PYTHON_ENV.update(PYTHONPATH=PACKAGE_PARENT, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
HOME_PATH = re.compile(r"/(?:Users|home)/[a-zA-Z0-9_.-]+(?:/|\b)")


def compress_zstd(data: bytes) -> bytes | None:
    """Compress bytes via Python 3.14 stdlib `compression.zstd` or fallback `zstd` CLI."""
    try:
        from compression import zstd  # type: ignore[import-not-found]

        return zstd.compress(data)
    except Exception:
        pass
    zstd_bin = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if Path("/opt/homebrew/bin/zstd").is_file() else "")
    if not zstd_bin:
        return None
    proc = subprocess.run([zstd_bin, "-q", "-c"], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
    return proc.stdout if proc.returncode == 0 else None


def source_directory(root):
    source = root / "src" / "memcore"
    if source.is_dir():
        return source
    warnings.warn("No source checkout. Checking installed memcore Python files only.", stacklevel=2)
    return Path(memcore.__file__).resolve().parent
