"""Phase 2D tests: unified vault resolution, setup/remember/search CLI, bilingual formatting, and stdlib PNG/wheel security."""
from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from memcore import cli
from memcore.config import VaultPaths, resolve_vault_dir
from memcore.onboarding import SetupError
from memcore.onboarding.export_scan import DOC_ASSETS, DOC_SVGS, PUBLIC_DOCS, validate_png, validate_svg, verify_wheel
from memcore.onboarding.exporter import export_oss
from memcore.version import SOURCE_VERSION
from test_layout import PYTHON_ENV


def _make_png(width=2, height=2, *, extra_chunk=None, corrupt_crc=False, trailing=b"") -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    def chunk(ctype: bytes, payload: bytes, bad_crc: bool = False) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        if bad_crc:
            crc ^= 0x1
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(width * 3) for _ in range(height))
    parts = [sig, chunk(b"IHDR", ihdr, bad_crc=corrupt_crc)]
    if extra_chunk is not None:
        parts.append(chunk(*extra_chunk))
    parts.append(chunk(b"IDAT", zlib.compress(raw)))
    parts.append(chunk(b"IEND", b""))
    return b"".join(parts) + trailing


class Phase2DCLITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.vault = self.root / "demo_vault"

    def run_cli(self, *args: str, expected_rc: int = 0) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(list(args))
        self.assertEqual(rc, expected_rc, buf.getvalue())
        return buf.getvalue()

    def test_setup_remember_search_human_and_json(self):
        # 1. Guided setup with first memory (human output in EN & ZH, plus --json).
        out = self.run_cli(
            "setup", "--vault", str(self.vault), "--non-interactive", "--lang", "en",
            "--first-memory", "Always keep SQLite WAL truncated to zero bytes",
            "--first-title", "WAL rule", "--first-type", "hard_constraint",
        )
        self.assertIn("MemCore setup complete", out)
        self.assertIn(str(self.vault), out)
        self.assertIn("init, first_memory", out)

        # 2. Manual remember (human ZH + JSON + idempotent replay).
        zh_out = self.run_cli(
            "remember", "Prefer deterministic single-bundle UI assets",
            "--title", "UI bundle", "--type", "project_decision", "--entity", "memcore_ui",
            "--idempotency-key", "cli-idem-1", "--vault", str(self.vault), "--no-daemon", "--lang", "zh",
        )
        self.assertIn("已保存并同步索引", zh_out)

        replay_json = json.loads(self.run_cli(
            "remember", "Prefer deterministic single-bundle UI assets",
            "--title", "UI bundle", "--type", "project_decision", "--entity", "memcore_ui",
            "--idempotency-key", "cli-idem-1", "--vault", str(self.vault), "--no-daemon", "--json",
        ))
        self.assertTrue(replay_json["ok"] and replay_json["idempotent_replay"])

        # 3. Search CLI (explicit default finds both; hook blocks generic query with clear guidance).
        s_json = json.loads(self.run_cli(
            "search", "deterministic single-bundle UI", "--vault", str(self.vault), "--no-daemon", "--json",
        ))
        self.assertEqual(s_json["mode"], "explicit")
        self.assertEqual(len(s_json["hits"]), 1)
        self.assertNotIn("trace", s_json)

        s_human = self.run_cli(
            "search", "how to configure nginx", "--mode", "hook",
            "--vault", str(self.vault), "--no-daemon", "--lang", "en",
        )
        self.assertIn("--mode explicit", s_human)

    def test_setup_dry_run_zero_writes_and_standalone_scheduler(self):
        # --dry-run must NEVER initialize vault, install model, or write first memory!
        dry = json.loads(self.run_cli(
            "setup", "--vault", str(self.vault), "--non-interactive", "--json",
            "--dry-run", "--first-memory", "must not write",
        ))
        self.assertTrue(dry["ok"] and dry["status"] == "dry_run")
        self.assertEqual(dry["planned_steps"], ["init", "first_memory"])
        self.assertEqual(dry["steps_completed"], [])
        self.assertFalse(self.vault.exists())

        # Standalone --scheduler print must run onboard step cleanly!
        sched = json.loads(self.run_cli(
            "setup", "--vault", str(self.vault), "--non-interactive", "--json",
            "--scheduler", "print", "--platform", "linux",
        ))
        self.assertTrue(sched["ok"])
        self.assertIn("onboard", sched["steps_completed"])
        self.assertIn("templates", sched["onboard"])

    def test_setup_partial_failure_reports_completed_steps(self):
        out = json.loads(self.run_cli(
            "setup", "--vault", str(self.vault), "--non-interactive", "--json",
            "--first-memory", "**bold** reserved title syntax",
            expected_rc=1,
        ))
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "partial_error")
        self.assertEqual(out["steps_completed"], ["init"])

    def test_resolve_vault_dir_installed_default(self):
        fake_home = self.root / "fake_home"
        fake_site = self.root / "site-packages/memcore/config.py"
        fake_site.parent.mkdir(parents=True)
        fake_site.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True), \
             patch("memcore.config.__file__", str(fake_site)), \
             patch("pathlib.Path.home", return_value=fake_home):
            self.assertEqual(resolve_vault_dir(None), (fake_home / "MemCore").resolve())

        with patch.dict(os.environ, {"MEMCORE_VAULT": str(self.vault)}, clear=True), \
             patch("memcore.config.__file__", str(fake_site)):
            self.assertEqual(resolve_vault_dir(None), self.vault.resolve())

    def test_light_help_for_new_commands(self):
        for cmd in ("setup", "remember", "search"):
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "memcore.cli", cmd, "--help"],
                capture_output=True, text=True, check=True,
                env=dict(PYTHON_ENV, PYTHONPROFILEIMPORTTIME="1"),
            )
            self.assertNotRegex(proc.stderr, r"\b(numpy|onnxruntime|tokenizers|socketserver)\b")


class Phase2DExportSecurityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.rules = self.root / "rules.txt"
        self.rules.write_text("SealedSecret\n", encoding="utf-8")

    def test_stdlib_png_validator_checks_chunks_crc_and_trailing(self):
        # Clean synthetic PNG passes
        validate_png(_make_png(4, 4))
        # Real committed demo screenshots, SVGs, and public docs pass
        repo_root = Path(__file__).resolve().parents[2]
        if (repo_root / "pyproject.toml").is_file():
            for rel in sorted(DOC_ASSETS):
                p = repo_root / rel
                self.assertTrue(p.is_file(), rel)
                validate_png(p.read_bytes())
            for rel in sorted(DOC_SVGS):
                p = repo_root / rel
                self.assertTrue(p.is_file(), rel)
                validate_svg(p.read_text(encoding="utf-8"))
            for rel in sorted(PUBLIC_DOCS):
                p = repo_root / rel
                self.assertTrue(p.is_file() and p.read_text(encoding="utf-8").strip(), rel)

        # Unsafe SVG constructs rejected
        for bad in (
            '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" onload="x()"></svg>',
            '<!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"/></svg>',
        ):
            with self.assertRaises(SetupError):
                validate_svg(bad)

        # Disallowed text metadata chunk rejected
        with self.assertRaisesRegex(SetupError, "Disallowed PNG chunk"):
            validate_png(_make_png(extra_chunk=(b"tEXt", b"Author\x00Hidden")))
        # Bad CRC rejected
        with self.assertRaisesRegex(SetupError, "CRC32"):
            validate_png(_make_png(corrupt_crc=True))
        # Trailing payload after IEND rejected
        with self.assertRaisesRegex(SetupError, "Trailing data"):
            validate_png(_make_png(trailing=b"hidden-zip"))
        # Dimensions exceeding limit rejected
        with self.assertRaisesRegex(SetupError, "IHDR"):
            validate_png(_make_png(width=4096, height=4))
        # Malformed ancillary chunk lengths / values rejected
        with self.assertRaisesRegex(SetupError, "gAMA"):
            validate_png(_make_png(extra_chunk=(b"gAMA", b"\x00" * 9)))
        with self.assertRaisesRegex(SetupError, "sRGB"):
            validate_png(_make_png(extra_chunk=(b"sRGB", b"\x09")))
        # Oversized decompressed IDAT payload (zip-bomb guard without unbounded flush) rejected
        ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
        def mk(ctype: bytes, payload: bytes) -> bytes:
            return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
        bomb_png = b"\x89PNG\r\n\x1a\n" + mk(b"IHDR", ihdr) + mk(b"IDAT", zlib.compress(b"\x00" * 65536)) + mk(b"IEND", b"")
        with self.assertRaisesRegex(SetupError, "size exceeds limit"):
            validate_png(bomb_png)

    def test_exporter_allows_ui_sources_and_doc_pngs_but_rejects_extras(self):
        repo, out = self.root / "repo", self.root / "out"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                env=env,
            ).decode().strip()

        def put(rel: str, data: bytes):
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

        git("init", "-q", "-b", "main", "--template=")
        put("README.md", b"# MemCore\n")
        put("src/memcore/core.py", b"x = 1\n")
        put("ui/package.json", b'{"name":"memcore-ui"}\n')
        put("ui/src/App.tsx", b"export function App() { return null; }\n")
        put("ui/node_modules/bad/index.js", b"SealedSecret\n")
        put("docs/assets/ui-home-light.png", _make_png(4, 4))
        put("docs/assets/unlisted.png", _make_png(4, 4))
        put("docs/assets/memcore-mark-light.svg", b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"/>\n')
        put("docs/assets/unlisted.svg", b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"/>\n')
        put("docs/install.md", b"# Install\n")
        put("docs/2026-12-26_internal_audit.md", b"SealedSecret\n")
        git("add", "-f", "--", ".")
        oid = git("commit-tree", git("write-tree"), "-m", "init")
        git("update-ref", "HEAD", oid)

        rep = export_oss(repo, out, self.rules, ref=oid)
        self.assertIn("ui/src/App.tsx", rep["files"])
        self.assertIn("docs/assets/ui-home-light.png", rep["files"])
        self.assertIn("docs/assets/memcore-mark-light.svg", rep["files"])
        self.assertIn("docs/install.md", rep["files"])
        self.assertNotIn("ui/node_modules/bad/index.js", rep["files"])
        self.assertNotIn("docs/assets/unlisted.png", rep["files"])
        self.assertNotIn("docs/assets/unlisted.svg", rep["files"])
        self.assertNotIn("docs/2026-12-26_internal_audit.md", rep["files"])

    def test_wheel_rejects_oversized_member(self):
        whl = self.root / "big.whl"
        with ZipFile(whl, "w") as z:
            z.writestr(f"memcore-{SOURCE_VERSION}.dist-info/METADATA", f"Name: memcore\nVersion: {SOURCE_VERSION}\n")
            for n in ("index.html", "styles.css", "app.js"):
                z.writestr("memcore/ui/static/" + n, "ok")
            # Highly compressible > 2 MiB text member caught BEFORE decompression!
            z.writestr("memcore/bomb.py", "a" * (2 * 1024 * 1024 + 10))
        with self.assertRaisesRegex(SetupError, "size limit"):
            verify_wheel(whl, self.rules)

        # Cumulative uncompressed wheel size > 20 MiB rejected before reading all members!
        cum_whl = self.root / "cum_big.whl"
        with ZipFile(cum_whl, "w", compression=ZIP_DEFLATED) as z:
            z.writestr(f"memcore-{SOURCE_VERSION}.dist-info/METADATA", f"Name: memcore\nVersion: {SOURCE_VERSION}\n")
            for n in ("index.html", "styles.css", "app.js"):
                z.writestr("memcore/ui/static/" + n, "ok")
            chunk_str = "a" * (1900 * 1024)
            for i in range(12):
                z.writestr(f"memcore/f{i}.py", chunk_str)
        with self.assertRaisesRegex(SetupError, "uncompressed size exceeds limit"):
            verify_wheel(cum_whl, self.rules)


if __name__ == "__main__":
    unittest.main()
