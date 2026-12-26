"""Stage both embedding assets together. Never publish a partially verified pair."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

from memcore.config import QUERY_PREFIX, VaultPaths
from memcore.model_identity import fingerprint
from memcore.onboarding import SetupError

REPO = "Xenova/bge-small-zh-v1.5"
HOSTS = {"hf": "https://huggingface.co", "mirror": "https://hf-mirror.com"}
MANIFEST = {
    "model_quantized.onnx": ("onnx/model_quantized.onnx",
                             "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc"),
    "tokenizer.json": ("tokenizer.json", "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
}


def _open(source, folder, name, remote):
    if source == "offline":
        if not folder:
            raise SetupError("offline requires --model-dir")
        root = Path(folder).expanduser()
        path = root / name
        if not path.is_file():
            path = root / remote
        if not path.is_file():
            raise SetupError(f"Missing model asset: {name}")
        return path.open("rb")
    if source not in HOSTS:
        raise SetupError("Unknown model source")
    return urllib.request.urlopen(f"{HOSTS[source]}/{REPO}/resolve/main/{remote}", timeout=60)


def _publish(stage, target):
    if not target.exists():
        os.replace(stage, target)
        return
    # Preserve unrelated files. Each replacement is atomic, and a failed second
    # replace restores the original first file without exposing half-written data.
    backup = stage.parent / "old"
    backup.mkdir()
    for name in MANIFEST:
        path = target / name
        if path.resolve() != path:
            raise SetupError("Refusing linked model file")
        if path.exists():
            shutil.copyfile(path, backup / name)
    published = []
    try:
        for name in MANIFEST:
            os.replace(stage / name, target / name)
            published.append(name)
    except BaseException:
        for name in reversed(published):
            if (backup / name).exists():
                os.replace(backup / name, target / name)
            else:
                (target / name).unlink()
        raise


def install_model(paths: VaultPaths, source="none", model_dir=None, allow_custom_model=False):
    if allow_custom_model and source != "offline":
        raise SetupError("--allow-custom-model requires offline mode")
    if source == "none":
        return {"source": "none", "installed": False}
    target = paths.embed_model_dir
    if target.resolve() != target:
        raise SetupError("Refusing linked model directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".model-") as tmp:
        stage = Path(tmp) / "new"
        stage.mkdir()
        for name, (remote, expected) in MANIFEST.items():
            digest = hashlib.sha256()
            with _open(source, model_dir, name, remote) as stream, (stage / name).open("xb") as dest:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    dest.write(chunk)
                if not dest.tell() or (not allow_custom_model and digest.hexdigest() != expected):
                    raise SetupError(f"SHA256 mismatch: {name}")
                dest.flush()
                os.fsync(dest.fileno())
        identity = fingerprint(stage, QUERY_PREFIX, "cls")
        _publish(stage, target)
    return dict(source=source, installed=True, fingerprint=identity, verified=not allow_custom_model)
