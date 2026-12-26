"""Unit tests for runtime surface drift checks, daemon health metadata, and dev_check gates."""

from __future__ import annotations

import json
import os
import plistlib
from memcore.retrieval.client import daemon_rpc
import tempfile
from memcore.platform.ipc import temp_ipc_dir
import threading
import time
import unittest
from pathlib import Path

from memcore.config import VaultPaths
from memcore.doctor import run_doctor
from memcore.doctor_runtime import check_daemon_freshness, check_runtime_surface, inspect_runtime_surface
from memcore.retrieval.daemon import EmbedUnixServer


def _write_valid_runtime_home(home: Path, vault_root: Path) -> None:
    hook_script = str(vault_root / "bin" / "agent_hook.py")
    agy_path = home / ".gemini" / "config" / "plugins" / "personal-memory" / "hooks.json"
    agy_path.parent.mkdir(parents=True, exist_ok=True)
    agy_path.write_text(
        json.dumps(
            {
                "personal-memory": {
                    "SessionStart": [{"type": "command", "command": f'/usr/bin/python3 "{hook_script}" --client antigravity --event SessionStart'}],
                    "PreInvocation": [{"type": "command", "command": f'/usr/bin/python3 "{hook_script}" --client antigravity --event PreInvocation'}],
                }
            }
        ),
        encoding="utf-8",
    )

    codex_path = home / ".codex" / "hooks.json"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [{"hooks": [{"command": f'/usr/bin/python3 "{hook_script}" --client codex --event SessionStart'}]}],
                    "UserPromptSubmit": [{"hooks": [{"command": f'/usr/bin/python3 "{hook_script}" --client codex --event UserPromptSubmit'}]}],
                }
            }
        ),
        encoding="utf-8",
    )

    claude_path = home / ".claude" / "settings.json"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text(
        json.dumps(
            {
                "secretFieldMustBeIgnored": "NEVER_LOG_THIS",
                "hooks": {
                    "SessionStart": [{"hooks": [{"command": f'/usr/bin/python3 "{hook_script}" --client claude --event SessionStart'}]}],
                    "UserPromptSubmit": [{"hooks": [{"command": f'/usr/bin/python3 "{hook_script}" --client claude --event UserPromptSubmit'}]}],
                },
            }
        ),
        encoding="utf-8",
    )

    la_dir = home / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True, exist_ok=True)
    with (la_dir / "io.test.personal-memory-embed.plist").open("wb") as fh:
        plistlib.dump(
            {
                "Label": "io.test.personal-memory-embed",
                "ProgramArguments": ["/opt/venv/bin/python", "-m", "memcore.cli", "daemon", "--vault", str(vault_root)],
                "ProcessType": "Interactive",
            },
            fh,
        )
    with (la_dir / "io.test.personal-memory-nightly.plist").open("wb") as fh:
        plistlib.dump(
            {
                "Label": "io.test.personal-memory-nightly",
                "ProgramArguments": ["/opt/venv/bin/python", "-m", "memcore.cli", "nightly", "--vault", str(vault_root), "--hourly-check"],
                "ProcessType": "Background",
            },
            fh,
        )


class _DummyEmbedder:
    model_tag = "test"
    model_fingerprint = "test-fp"
    dim = 4


class _DummyCache:
    loaded_rev = 1
    reload_count = 0

    def ensure_fresh(self, force: bool = False) -> int:
        return 0


class DevWorkflowTests(unittest.TestCase):
    def test_doctor_runtime_sandbox_skips_host_checks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc_rt_sb_") as tmp:
            paths = VaultPaths.from_dir(tmp)
            st, detail = check_runtime_surface(paths)
            self.assertEqual(st, "PASS")
            self.assertIn("sandbox", detail)

            doc = dict((name, status) for name, status, _ in run_doctor(vault_dir=paths.root))
            self.assertEqual(doc["runtime-surface"], "PASS")

    def test_doctor_runtime_all_pass_and_drift_detection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc_rt_ok_") as tmp:
            root = Path(tmp) / "vault"
            home = Path(tmp) / "home"
            (root / "src" / "memcore" / "retrieval").mkdir(parents=True, exist_ok=True)
            ret_file = root / "src" / "memcore" / "retrieval" / "daemon.py"
            ret_file.write_text("# dummy\n", encoding="utf-8")
            old_ts = time.time() - 60.0
            os.utime(ret_file, (old_ts, old_ts))
            _write_valid_runtime_home(home, root)
            paths = VaultPaths.from_dir(root)

            fresh_health = {"ok": True, "started_at": time.time(), "pid": 12345}
            rep = inspect_runtime_surface(paths, home_dir=home, daemon_health=fresh_health, code_root=root)
            self.assertEqual(rep["status"], "PASS", rep["detail"])
            self.assertEqual(rep["hooks_ok"], 3)
            self.assertEqual(rep["plists_ok"], 2)
            self.assertFalse(rep["daemon"]["stale"])
            self.assertNotIn("NEVER_LOG_THIS", rep["detail"])

            # 1. Stale daemon detection (file modified after daemon started_at)
            stale_health = {"ok": True, "started_at": old_ts - 120.0, "pid": 12345}
            f_res = check_daemon_freshness(paths, daemon_health=stale_health, code_root=root)
            self.assertTrue(f_res["stale"])
            self.assertIn(str(Path("src/memcore/retrieval/daemon.py")), f_res["detail"])

            # 2. Missing started_at (legacy daemon)
            old_daemon = check_daemon_freshness(paths, daemon_health={"ok": True}, code_root=root)
            self.assertTrue(old_daemon["stale"])
            self.assertIn("missing started_at", old_daemon["detail"])

            # 3. Embed plist drift (Background + Nice=10) & broken Claude hook
            embed_plist = home / "Library" / "LaunchAgents" / "io.test.personal-memory-embed.plist"
            with embed_plist.open("wb") as fh:
                plistlib.dump(
                    {
                        "Label": "io.test.personal-memory-embed",
                        "ProgramArguments": ["/opt/venv/bin/python", "-m", "memcore.cli", "daemon", "--vault", str(root)],
                        "ProcessType": "Background",
                        "Nice": 10,
                    },
                    fh,
                )
            (home / ".claude" / "settings.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
            rep_drift = inspect_runtime_surface(paths, home_dir=home, daemon_health=fresh_health, code_root=root)
            self.assertEqual(rep_drift["status"], "WARN")
            self.assertTrue(any("hook:claude" in x for x in rep_drift["hooks_issues"]))
            self.assertTrue(any("ProcessType=Background" in x and "Nice=10" in x for x in rep_drift["plist_issues"]))

    def test_standard_names_and_unknown_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            home, root = Path(tmp) / "home", Path(tmp) / "vault"
            _write_valid_runtime_home(home, root)
            agy = home / ".gemini/config/plugins/personal-memory"
            config = agy / "hooks.json"
            raw = json.loads(config.read_text())
            config.write_text(json.dumps({"memcore": raw["personal-memory"]}))
            agy.rename(agy.with_name("memcore"))
            agents = home / "Library/LaunchAgents"
            for old, new in (("embed", "embed-daemon"), ("nightly", "nightly")):
                (agents / f"io.test.personal-memory-{old}.plist").rename(agents / f"io.memcore.{new}.plist")
            paths = VaultPaths.from_dir(root)
            health = {"ok": True, "started_at": time.time()}
            report = inspect_runtime_surface(paths, home, health, code_root=root)
            self.assertEqual((report["hooks_ok"], report["plists_ok"]), (3, 2))
            self.assertEqual(report["status"], "WARN")
            self.assertTrue(report["daemon"]["unknown"])
            pkg = root / "src/memcore"
            (pkg / "retrieval").mkdir(parents=True)
            (pkg / "retrieval/daemon.py").touch()
            self.assertEqual(inspect_runtime_surface(paths, home, health, code_root=root)["status"], "PASS")
            health["package_path"] = str(root / "missing/memcore/__init__.py")
            self.assertEqual(inspect_runtime_surface(paths, home, health, code_root=root)["status"], "WARN")

    def test_embed_server_health_exposes_started_at_and_pid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc_srv_", dir=temp_ipc_dir()) as tmp:
            sock_path = Path(tmp) / "embed.sock"
            srv = EmbedUnixServer(sock_path, _DummyEmbedder(), _DummyCache())  # type: ignore[arg-type]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                resp = daemon_rpc({"op": "health"}, sock_path, timeout=2)
                self.assertTrue(resp["ok"])
                self.assertIsInstance(resp["started_at"], float)
                self.assertGreater(resp["started_at"], 1_700_000_000.0)
                self.assertEqual(resp["pid"], os.getpid())
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2.0)

    def test_dev_check_pure_gate_helpers(self) -> None:
        from memcore.ops import dev_gate as dc
        from memcore.retrieval.bench_gate import evaluate_bench_result
        self.assertEqual(dc.evaluate_managed_data_guard(["AGENTS.md", "bin/dev_check.py"])[0], "PASS")
        self.assertEqual(dc.evaluate_managed_data_guard(["PROFILE.md"])[0], "FAIL")
        self.assertEqual(dc.evaluate_managed_data_guard(["observations/2026-12-25.md"], allow_managed_dirty=True)[0], "WARN")

        from bench_fixture import passing_bench
        good_bench = passing_bench()
        self.assertEqual(evaluate_bench_result(good_bench)[0], "PASS")
        bad_bench = {**good_bench, "q2_fpr": 0.0417, "failures": [{"quadrant": "Q2"}]}
        self.assertEqual(evaluate_bench_result(bad_bench)[0], "FAIL")

        self.assertEqual(
            dc.evaluate_release_git_state(is_worktree=False, branch="main", dirty_paths=[], ahead_count=0)[0],
            "PASS",
        )
        self.assertEqual(
            dc.evaluate_release_git_state(is_worktree=True, branch="fix/x", dirty_paths=["a.py"], ahead_count=1)[0],
            "FAIL",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
