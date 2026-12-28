"""Synthetic Git objects and archives only. Never stage or edit the checkout."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from importlib import metadata
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import memcore
from memcore import cli
from memcore.onboarding import SetupError, exporter
from memcore.onboarding.exporter import export_oss, scan_log_text, verify_wheel
from memcore.onboarding.export_scan import BUILTIN
from memcore.version import SOURCE_VERSION

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ["memcore/ui/static/" + item for item in ("index.html", "styles.css", "app.js")]


class ExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.out = self.root / "source", self.root / "out"
        self.rules = self.root / "rules.txt"
        self.rules.write_text("# comment\n\nSealedWord\nre:restricted[0-9]+\n", encoding="utf-8")
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main", "--template=")
        self.git("config", "core.autocrlf", "false")
        self.put("README.md", b"public\n")
        self.put("src/memcore/core.py", b"ok = True\n")
        self.put("tests/unit/a.py", b"")
        self.put("tests/benchmarks/data.json", b"{}")
        self.put("state/private.json", b"sealedword")
        self.put(".gitignore", b"sealedword\n")
        self.oid = self.snapshot()

    def git(self, *args, data=None, repo=None):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(
            ["git", "-C", str(repo or self.repo), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", *args], input=data, env=env).decode().strip()

    def put(self, name, data):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def snapshot(self, *, stage=True):
        if stage:
            self.git("add", "-f", "--", ".")
        oid = self.git("commit-tree", self.git("write-tree"), "-m", "fixture")
        self.git("update-ref", "HEAD", oid)
        return oid

    def export(self, **options):
        return export_oss(self.repo, self.out, self.rules, **options)

    def rejected(self, **options):
        with self.assertRaises((SetupError, OSError)):
            self.export(**options)
        self.assertFalse(self.out.exists())

    def test_fixed_commit_and_single_root(self):
        self.put("README.md", b"new")
        self.snapshot()
        self.put("README.md", b"sealedword")
        self.put("src/memcore/untracked.py", b"sealedword")
        with patch.dict(os.environ, GIT_AUTHOR_NAME="sealedword", GIT_COMMITTER_EMAIL="sealedword"):
            result = self.export(ref=self.oid, init_git=True)
        self.assertEqual(result["source_commit"], self.oid)
        self.assertEqual(result["export_commit"], self.git("rev-parse", "HEAD", repo=self.out))
        self.assertEqual(self.git("rev-list", "--count", "HEAD", repo=self.out), "1")
        self.assertEqual(self.git("remote", repo=self.out), "")
        self.assertEqual(self.git("status", "--porcelain", repo=self.out), "")
        self.assertEqual(result["files"], [".gitignore", "README.md", "src/memcore/core.py",
                                           "tests/benchmarks/data.json", "tests/unit/a.py"])
        self.assertEqual(result["file_count"], 5)
        self.assertTrue(result["specified_rules_zero_hits"] and result["manual_review_required"])
        self.assertEqual((self.out / "README.md").read_bytes(), b"public\n")
        self.assertIn(b"*.sqlite*", (self.out / ".gitignore").read_bytes())
        self.assertFalse((self.out / "state").exists())
        manifest = {n: hashlib.sha256((self.out / n).read_bytes()).hexdigest() for n in result["files"]}
        expected = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(result["manifest_sha256"], expected.hexdigest())

    def test_cli_and_empty_directory(self):
        self.out.mkdir()
        argv = ["export-oss", "--repo", str(self.repo), "--out", str(self.out), "--json"]
        with redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(cli.main(argv + ["--blocklist", str(self.rules)]), 0)
        self.assertIsNone(json.loads(stream.getvalue())["export_commit"])
        self.assertFalse((self.out / ".git").exists())
        with redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(cli.main(argv + ["--blocklist", str(self.root / "sealedword")]), 1)
        self.assertNotIn("sealedword", stream.getvalue())

    def test_no_destination_overlap_or_overwrite(self):
        for out in (self.repo, self.repo / "nested", self.root):
            with self.assertRaises(SetupError):
                export_oss(self.repo, out, self.rules)
        self.out.mkdir()
        entry = self.out / ".keep"
        entry.write_bytes(b"preserve")
        with self.assertRaises(SetupError):
            self.export()
        self.assertEqual(entry.read_bytes(), b"preserve")

    def test_linked_destination(self):
        target = self.root / "target"
        target.mkdir()
        try:
            self.out.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlink privilege unavailable ({type(exc).__name__})")
        with self.assertRaises(SetupError):
            self.export()
        self.assertFalse(list(target.iterdir()))

    def test_git_links_and_submodules(self):
        blob = self.git("hash-object", "-w", "--stdin", data=b"../outside")
        for mode, oid in (("120000", blob), ("160000", self.oid)):
            self.git("update-index", "--add", "--cacheinfo", mode, oid, "src/memcore/link.py")
            self.snapshot(stage=False)
            self.rejected()

    def test_final_tree_is_read_back_and_scanned(self):
        git = exporter._git

        def drift(repo, *args, **kwargs):
            if repo != self.repo and args[0] == "write-tree":
                (repo / "README.md").write_bytes(b"sealedword")
                git(repo, "add", "--", "README.md")
            return git(repo, *args, **kwargs)

        with patch.object(exporter, "_git", side_effect=drift):
            with self.assertRaisesRegex(SetupError, "matched on tree"):
                self.export(init_git=True)
        self.assertFalse(self.out.exists())

    def test_binary_or_unknown_suffix(self):
        for suffix, data in (("bin", b"text"), ("py", b"\xff"), ("txt", b"\0")):
            path = "src/memcore/file." + suffix
            self.put(path, data)
            self.snapshot()
            self.rejected()
            (self.repo / path).unlink()

    def test_invalid_blocklist(self):
        self.rules.unlink()
        self.rejected()
        for data in (b"", b"# ignored\n \n", b"re:[", b"re:", b"\xff"):
            self.rules.write_bytes(data)
            self.rejected()
        with patch.object(Path, "read_text", side_effect=PermissionError):
            self.rejected()

    def test_paths_contents_identities_and_log(self):
        self.put("src/memcore/sealedword.py", b"ok")
        self.snapshot()
        self.rejected()
        (self.repo / "src/memcore/sealedword.py").unlink()
        self.put("README.md", b"restricted789")
        self.snapshot()
        self.rejected()
        self.rejected(ref=self.oid, init_git=True, author_name="SealedWord")
        self.rejected(ref=self.oid, init_git=True, author_email="sealedword@example.org")
        self.assertTrue(scan_log_text("ok", self.rules)["specified_rules_zero_hits"])
        with self.assertRaises(SetupError):
            scan_log_text("build SEALEDWORD failed", self.rules)

    def test_public_handle_has_narrow_scope(self):
        self.rules.write_text("exampledev\nsealedword\n", encoding="utf-8")
        url = b"https://github.com/exampledev/memcore"
        self.put("README.md", url)
        oid = self.snapshot()
        self.rejected()
        opts = dict(allow_public_handles=["exampledev"], init_git=True, author_name="exampledev",
                    author_email="exampledev@users.noreply.github.com")
        for tail in (b" sealedword", b" private exampledev", b"/sealedword"):
            self.put("README.md", url + tail)
            self.snapshot()
            self.rejected(**opts)
        self.rules.write_text("re:exampledev\n", encoding="utf-8")
        self.rejected(ref=oid, **opts)
        self.rules.write_text("exampledev\nsealedword\n", encoding="utf-8")
        self.assertTrue(self.export(ref=oid, **opts)["export_commit"])

    def test_builtins_always_apply(self):
        for text in ("/" + "Users/" + "sample", "/" + "home/" + "sample", "C:" + "\\Users\\" + "sample",
                     "personal_" + "life", "Personal" + "LifeAdapter", "life_cli_" + "patcher",
                     "patch-" + "life-cli", "sk-" + "a" * 20, "ghp_" + "b" * 20,
                     "github_pat_" + "c" * 32, "BEGIN " + "RSA PRIVATE KEY"):
            with self.assertRaises(SetupError):
                scan_log_text(text, self.rules, ["exampledev"])

    def wheel(self, extra=None, version=SOURCE_VERSION, missing=None):
        path = self.root / "sample.whl"
        with ZipFile(path, "w") as z:
            z.writestr(f"memcore-{SOURCE_VERSION}.dist-info/METADATA", f"Name: memcore\nVersion: {version}\n")
            for name in ASSETS:
                if name != missing:
                    z.writestr(name, "asset")
            if extra:
                z.writestr(*extra)
        return path

    def test_wheel_members_digest_and_version(self):
        for extra in (("memcore/sealedword.py", "ok"), ("memcore/a.py", "sealedword"),
                      ("../escape.py", "ok"), ("memcore/a.py", b"\xfe")):
            with self.assertRaises(SetupError):
                verify_wheel(self.wheel(extra), self.rules)
        for name in ASSETS:
            self.rejected(verify_wheel_path=self.wheel(missing=name))
        self.rejected(verify_wheel_path=self.wheel(version="0.0.0"))
        path = self.wheel()
        self.rejected(verify_wheel_path=path, expected_sha256="0" * 64)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(self.export(verify_wheel_path=path, expected_sha256=digest)["wheel_sha256"], digest)

    def test_release_files_and_version(self):
        self.assertEqual(memcore.__version__, SOURCE_VERSION)
        self.assertEqual(SOURCE_VERSION, "0.6.0")
        if not (ROOT / "pyproject.toml").is_file():
            self.assertEqual(metadata.version("memcore"), SOURCE_VERSION)
            self.assertTrue(metadata.metadata("memcore").get_payload().strip())
            return
        for filename in ("LICENSE", "README.md", "README_zh.md", ".github/workflows/ci.yml", "pyproject.toml"):
            body = (ROOT / filename).read_text(encoding="utf-8")
            self.assertTrue(body.strip())
            self.assertIsNone(BUILTIN.search(body))
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["version"], SOURCE_VERSION)
        self.assertEqual(project["license"], "MIT")
        self.assertEqual(project["readme"], "README.md")


class CoreDoctorTests(unittest.TestCase):
    def test_optional_endpoint_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            vault = Path(tmp) / "vault"
            args = ["--vault", str(vault)]
            self.assertEqual(cli.main(["init", *args, "--json"]), 0)
            doctor = ["doctor", *args, "--codex-dir", str(Path(tmp) / "home/.codex")]
            self.assertEqual(cli.main(doctor), 1)
            self.assertIn("[FAIL] embed-daemon", output.getvalue())
            self.assertEqual(cli.main([*doctor, "--no-daemon"]), 0)
            self.assertIn("[WARN] embed-daemon", output.getvalue())
            from memcore.doctor import run_doctor
            home = Path(tmp) / "home"
            with patch("memcore.doctor_runtime.health_via_daemon", side_effect=AssertionError):
                report = run_doctor(vault, home_dir=home, codex_dir=home / ".codex", use_daemon=False)
            self.assertIn("skipped (--no-daemon)", dict((k, d) for k, _, d in report)["runtime-surface"])
            (vault / "working.md").unlink()
            self.assertEqual(cli.main([*doctor, "--no-daemon"]), 1)


if __name__ == "__main__":
    unittest.main()
