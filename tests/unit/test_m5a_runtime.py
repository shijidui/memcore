"""Scheduling previews, credential API mocks and isolated installed-runtime identity."""
from __future__ import annotations

import ctypes
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

import memcore
from memcore import cli, doctor_runtime as runtime, model_identity
from memcore.config import VaultPaths
from memcore.ops import launchd
from memcore.platform import keyring, scheduler
from memcore.retrieval.bench_runner import _pid_rss_mb


class KeyringTests(unittest.TestCase):
    def test_env_first_and_native_commands(self):
        with patch.dict(os.environ, {"TEST_API": " example "}), \
                patch("subprocess.run", side_effect=AssertionError), \
                patch.object(keyring, "_credential", side_effect=AssertionError):
            self.assertEqual(keyring.resolve_api_key("TEST_API"), "example")
        for system, argv in [("darwin", ["security", "find-generic-password", "-s", "fixture", "-w"]),
                             ("linux", ["secret-tool", "lookup", "service", "fixture"])]:
            with patch.object(sys, "platform", system), patch("subprocess.run") as run, \
                    patch("builtins.open", side_effect=AssertionError), \
                    patch.object(Path, "read_text", side_effect=AssertionError):
                run.return_value = Mock(returncode=0, stdout=" example\n")
                self.assertEqual(keyring.resolve_api_key("", "fixture"), "example")
                self.assertEqual(run.call_args.args[0], argv)
                self.assertFalse(run.call_args.kwargs.get("shell", False))
                for error in (FileNotFoundError(), subprocess.TimeoutExpired("fixture", 2)):
                    run.side_effect = error
                    self.assertEqual(keyring.resolve_api_key("", "fixture"), "")

    def test_credential_blob_and_release(self):
        api = Mock()
        blob = ctypes.create_string_buffer("example".encode("utf-16-le"))

        def read(service, kind, flags, output):
            self.assertEqual((service, kind, flags), ("fixture", 1, 0))
            entry = output._obj._type_()
            entry.CredentialBlob = ctypes.addressof(blob)
            entry.CredentialBlobSize = len(blob.raw) - 1
            output._obj.contents = entry
            return True

        api.CredReadW.side_effect = read
        with patch.object(sys, "platform", "win32"), patch("subprocess.run", side_effect=AssertionError), \
                patch.object(ctypes, "WinDLL", create=True, return_value=api) as load:
            self.assertEqual(keyring.resolve_api_key("", "fixture"), "example")
            load.assert_called_once_with("advapi32")
            api.CredFree.assert_called_once()
            api.CredReadW.side_effect = None
            api.CredReadW.return_value = False
            self.assertEqual(keyring.resolve_api_key("", "fixture"), "")
            api.CredFree.assert_called_once()
            load.side_effect = OSError()
            self.assertEqual(keyring.resolve_api_key("", "fixture"), "")


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.v = VaultPaths.from_dir(Path(tmp.name) / "data & vault")
        self.src = self.v.root / "src" / "memcore"
        self.pkg = self.v.root.parent / "site-packages" / "memcore"
        for folder in (self.src, self.pkg):
            folder.mkdir(parents=True)
            (folder / "__init__.py").touch()

    def test_installed_previews(self):
        for system in ("macos", "linux", "windows"):
            files = scheduler.scheduler_templates(self.v.root, platform=system, installed=True)
            self.assertEqual(len(files), 3 if system == "linux" else 2)
            for name, text in files.items():
                self.assertNotIn("PYTHONPATH", text)
                self.assertNotIn(str(self.v.root / "src"), text)
                if name.endswith(".timer"):
                    self.assertEqual(name, "memcore-nightly.timer")
                    self.assertIn("OnCalendar=*-*-* 23:30:00", text)
                    self.assertIn("OnUnitActiveSec=1h", text)
                    continue
                for flag in ("-I", "-B", "--vault"):
                    self.assertIn(flag, text)
                if name.endswith(".plist"):
                    parsed = plistlib.loads(text.encode())
                    self.assertEqual(parsed["ProgramArguments"][1:5], ["-I", "-B", "-m", "memcore.cli"])
                    self.assertIn(str(self.v.root), parsed["ProgramArguments"])
                if name.endswith(".xml"):
                    task = ET.fromstring(text)
                    args = task.findtext(".//{*}Arguments")
                    self.assertTrue(args.startswith("-I -B -m memcore.cli "))
                    self.assertIn(str(self.v.root), args)
                    if "nightly" in name:
                        self.assertIn("23:30:00", task.findtext(".//{*}StartBoundary"))
                        self.assertEqual(task.findtext(".//{*}Interval"), "PT1H")
                    else:
                        self.assertIsNotNone(task.find(".//{*}LogonTrigger"))

    def test_automatic_and_explicit_source(self):
        with patch.object(memcore, "__file__", str(self.pkg / "__init__.py")):
            for build in (launchd.build_nightly_plist, launchd.build_daemon_plist):
                spec = build(self.v.root)
                self.assertNotIn("PYTHONPATH", spec["EnvironmentVariables"])
                self.assertIn("-I", spec["ProgramArguments"])
                src = build(self.v.root, installed=False)
                self.assertEqual(src["EnvironmentVariables"]["PYTHONPATH"], str(self.src.parent))
                self.assertNotIn("-I", src["ProgramArguments"])
            for name, options in [("launchd", []), ("scheduler", ["--platform", "windows"])]:
                with redirect_stdout(io.StringIO()) as buf:
                    self.assertEqual(cli.main([name, "--print", "--target", "nightly",
                                               "--vault", str(self.v.root), *options]), 0)
                self.assertNotIn("PYTHONPATH", buf.getvalue())
                self.assertIn("-I", buf.getvalue())
                if name == "scheduler":
                    self.assertIn("schtasks /Create", buf.getvalue())
                    self.assertNotIn("daemon", buf.getvalue())
                else:
                    self.assertEqual(plistlib.loads(buf.getvalue().encode())["Label"], "io.memcore.nightly")

    def test_strict_cutover(self):
        self.v.embed_model_dir.mkdir(parents=True)
        for name in ("model_quantized.onnx", "tokenizer.json"):
            (self.v.embed_model_dir / name).write_bytes(b"fixture")
        expected = model_identity.disk_identity(self.v)
        version = memcore.__version__
        init = self.pkg / "__init__.py"
        good = dict(ok=True, package_path=str(init), version=version, model_fingerprint=expected.fingerprint)
        with patch.object(memcore, "__file__", str(init)), patch.object(runtime, "health_via_daemon") as health:
            verify = runtime.verify_installed_runtime
            health.return_value = good
            self.assertEqual(verify(self.v, version, self.pkg)[0], "PASS")
            self.assertEqual(verify(self.v, version, self.src)[0], "FAIL")
            self.assertEqual(verify(self.v, "wrong", self.pkg)[0], "FAIL")
            with patch.object(memcore, "__file__", str(self.src / "__init__.py")):
                self.assertEqual(verify(self.v, version, self.src)[0], "FAIL")
            for change in (dict(version="other"), dict(package_path=str(self.src / "__init__.py")),
                           dict(model_fingerprint="other"), dict(model_fingerprint=""), dict(ok=False)):
                health.return_value = {**good, **change}
                self.assertEqual(verify(self.v, version, self.pkg)[0], "FAIL")
            self.assertIsNone(runtime._latest_daemon_source_mtime()[0])
            (self.pkg / "retrieval").mkdir()
            daemon = self.pkg / "retrieval" / "daemon.py"
            daemon.touch()
            self.assertEqual(runtime._latest_daemon_source_mtime()[0], daemon.stat().st_mtime)

    def test_hook_options(self):
        with patch.object(sys, "stdin", io.StringIO("{}")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["hook", "--vault", str(self.v.root), "--client=agy"]), 0)
            self.assertEqual(out.getvalue().strip(), "{}")
            self.assertEqual(cli.main(["hook", "--help"]), 0)
            self.assertIn("--event", out.getvalue())
        for invalid in ([], ["--client=other"], ["--client=agy", "--event=bad"], ["--unknown"]):
            with patch.object(sys, "stderr", io.StringIO()), self.assertRaises(SystemExit) as exc:
                cli.main(["hook", *invalid])
            self.assertEqual(exc.exception.code, 2)

    def test_hook_client_aliases(self):
        from memcore.hooks.cli import extract_workspace_context
        for name, expected in (("agy", "antigravity"), ("claude_code", "claude"),
                               ("claude-code", "claude"), ("codex-cli", "codex")):
            self.assertEqual(extract_workspace_context(name, {}, env={}).client, expected)

    def test_hooks_and_missing_ps(self):
        suffix = ' --client codex --event SessionStart'
        for start in ('python -B -m memcore.cli hook', 'python3.14 -I -B -m memcore.cli hook', 'memcore hook'):
            cmd = f'{start} --vault "{self.v.root}"' + suffix
            self.assertTrue(runtime._matches_hook(cmd, self.v.root, "codex", "SessionStart"))
            for wrong in (start + suffix, "echo " + cmd, cmd + " --vault wrong"):
                self.assertFalse(runtime._matches_hook(wrong, self.v.root, "codex", "SessionStart"))
        with patch("shutil.which", return_value=None):
            self.assertEqual(_pid_rss_mb(1), 0.0)
        with patch("subprocess.check_output", side_effect=FileNotFoundError):
            self.assertEqual(_pid_rss_mb(1), 0.0)
