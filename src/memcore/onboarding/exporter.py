"""Export a reviewed subset of one Git commit without copying repository history."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from memcore.onboarding import SetupError, execute
from memcore.onboarding.export_scan import (
    DOC_ASSETS, DOC_SVGS, PUBLIC_DOCS, Scanner, check_archive, decode, scan_log_text,
    validate_name, validate_png, validate_svg, verify_wheel,
)
from memcore.platform.fs_acl import is_link

__all__ = ["export_oss", "main", "scan_log_text", "verify_wheel"]

PUBLIC = "shijidui"
UI_FILES = {"ui/package.json", "ui/package-lock.json", "ui/tsconfig.json", "ui/vite.config.ts", "ui/index.html"}
FILES = {
    "LICENSE", "README.md", "README_zh.md", "pyproject.toml", ".github/workflows/ci.yml",
    *UI_FILES, *DOC_ASSETS, *DOC_SVGS, *PUBLIC_DOCS,
}
TREES = ("src/memcore/", "tests/unit/", "tests/benchmarks/", "ui/src/")
IGNORE = b".index/\n*.sqlite*\n__pycache__/\n*.py[cod]\ndist/\nbuild/\n*.egg-info/\n.venv/\n.DS_Store\nui/node_modules/\n"


def _git(repo, *args, identity=None):
    # Never inherit a caller's index, alternate objects, signing, filters or hooks.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    if identity:
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"], env[f"GIT_{role}_EMAIL"] = identity
    proc = subprocess.run(["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
                          env=env, stdin=subprocess.DEVNULL, capture_output=True)
    if proc.returncode:
        raise SetupError("Git snapshot operation failed")
    return proc.stdout


def _snapshot(repo, commit, scanner, *, final=False):
    files = {}
    for entry in _git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not entry:
            continue
        header, raw = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise SetupError("Links, submodules and special entries are forbidden")
        name = decode(raw)
        if name not in FILES and not name.startswith(TREES):
            if not final:
                continue
            if name != ".gitignore":
                raise SetupError("Unexpected entry in export commit")
        scanner.check(name, "path")
        validate_name(name)
        data = _git(repo, "cat-file", "blob", oid.decode("ascii"))
        if name in DOC_ASSETS:
            validate_png(data)
        else:
            text = decode(data)
            if name in DOC_SVGS:
                validate_svg(text)
            surface = "tree" if final else "content"
            scanner.check(text, "exporter" if name == "src/memcore/onboarding/exporter.py" else surface)
        files[name] = data
    if not files:
        raise SetupError("No exportable files")
    if not final:
        scanner.check(".gitignore", "path")
        scanner.check(decode(IGNORE), "content")
        files[".gitignore"] = IGNORE
    return files


def _clean_commit(stage, files, scanner, name, email):
    for value in (name, email):
        scanner.check(value, "identity")
        if not value.strip() or any(c in value for c in "\r\n<>\0"):
            raise SetupError("Invalid export identity")
    _git(stage, "init", "-q", "-b", "main", "--template=")
    _git(stage, "add", "-f", "--", ".")
    tree = _git(stage, "write-tree").decode().strip()
    message = "Initial public snapshot"
    scanner.check(message, "commit")
    commit = _git(stage, "commit-tree", tree, "-m", message, identity=(name, email)).decode().strip()
    _git(stage, "update-ref", "HEAD", commit)
    actual = decode(_git(stage, "show", "-s", "--format=%an%x1f%ae%x1f%cn%x1f%ce", commit)).rstrip("\r\n")
    fields = actual.split("\x1f")
    if fields != [name, email, name, email]:
        raise SetupError("Unexpected Git identity")
    for value in fields:
        scanner.check(value, "identity")
    if _snapshot(stage, commit, scanner, final=True) != files:
        raise SetupError("Git tree differs from scanned snapshot")
    return commit


def _destination(repo, out):
    if out.exists() or out.is_symlink():
        if is_link(out) or not out.is_dir() or any(out.iterdir()):
            raise SetupError("Output must be an empty, unlinked directory")
    target = out.resolve()
    if target.is_relative_to(repo) or repo.is_relative_to(target):
        raise SetupError("Output overlaps source repository")
    return target


def export_oss(repo, out, blocklist_path, *, ref="HEAD", init_git=False, author_name=PUBLIC,
               author_email=PUBLIC + "@users.noreply.github.com", allow_public_handles=(),
               verify_wheel_path=None, expected_sha256=None):
    scanner = Scanner(blocklist_path, allow_public_handles)
    repo = Path(repo).resolve(strict=True)
    if _git(repo, "rev-parse", "--show-prefix").strip() or not (repo / ".git").exists():
        raise SetupError("Expected the root of a Git worktree")
    target = _destination(repo, Path(out))
    source = _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    files = _snapshot(repo, source, scanner)
    manifest = {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    report = dict(ok=True, specified_rules_zero_hits=True, manual_review_required=True, source_commit=source,
                  export_commit=None, file_count=len(files), files=list(manifest), manifest_sha256=digest)
    if verify_wheel_path:
        report.update(check_archive(verify_wheel_path, scanner, expected_sha256))
    elif expected_sha256 is not None:
        raise SetupError("Expected a wheel to verify")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".memcore-export-") as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        for name, data in files.items():
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(data)
        if init_git:
            report["export_commit"] = _clean_commit(stage, files, scanner, author_name, author_email)
        if _destination(repo, Path(out)) != target:
            raise SetupError("Output path changed")
        if os.name == "nt" and target.exists():
            target.rmdir()  # Windows rename requires an absent destination.
        stage.rename(target)
    return report


def main(argv=None):
    p = argparse.ArgumentParser(prog="memcore export-oss", description=__doc__, allow_abbrev=False)
    for flag in ("repo", "out", "blocklist"):
        p.add_argument("--" + flag, type=Path, required=True)
    p.add_argument("--ref", default="HEAD")
    p.add_argument("--init-git", action="store_true")
    p.add_argument("--author-name", default=PUBLIC)
    p.add_argument("--author-email", default=PUBLIC + "@users.noreply.github.com")
    p.add_argument("--allow-public-handle", action="append", default=[])
    p.add_argument("--verify-wheel", type=Path)
    p.add_argument("--expected-sha256")
    p.add_argument("--json", action="store_true")
    return execute(p.parse_args(argv), lambda a: export_oss(
        a.repo, a.out, a.blocklist, ref=a.ref, init_git=a.init_git, author_name=a.author_name,
        author_email=a.author_email, allow_public_handles=a.allow_public_handle,
        verify_wheel_path=a.verify_wheel, expected_sha256=a.expected_sha256))
