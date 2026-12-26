"""Isolated new-user lifecycle, with no real clients or remote model calls."""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_layout import PYTHON_ENV

from memcore.cli import main
from memcore.config import VaultPaths, load_config
from memcore.doctor_runtime import _matches_hook
from memcore.model_identity import disk_identity
from memcore.onboarding import clients, models
from memcore.onboarding.import_cmd import build_parser, run_import
from memcore.ops import nightly
from memcore.ops.git_sync import git_sync_vault
from memcore.ops.ingest_policy import resolve_ingest_policy, resolve_llm_policy
from memcore.ops.permissions import check_vault_permissions
from memcore.providers.llm import ScriptedLLMProvider


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) for p in root.rglob("*") if p.is_file()}


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "fake home"
        self.v = VaultPaths.from_dir(self.root / "vault 中文")
        self.scheduler = self.root / "scheduler"
        self.args = ["--home-dir", str(self.home), "--scheduler-dir", str(self.scheduler), "--installed"]

    def cli(self, cmd, *args, code=0):
        stream = io.StringIO()
        with redirect_stdout(stream):
            rc = main([cmd, "--json", "--vault", str(self.v.root), *args])
        self.assertEqual(rc, code, stream.getvalue())
        return json.loads(stream.getvalue())

    def write_log(self, name="sample", fact="配色采用蓝色"):
        path = self.home / ".claude/projects/demo" / (name + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [dict(type="user", timestamp=f"2026-01-02T00:00:0{n}Z", message=dict(content=text))
                for n, text in enumerate(["BEFORE_MARKER", fact])]
        path.write_bytes(b"\n".join(json.dumps(r).encode() for r in rows))
        return path

    def test_safe_default_and_repeat(self):
        self.write_log()
        v = self.v
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, MEMCORE_API_KEY="fake", DEEPSEEK_API_KEY="fake",
                                           HOME=str(self.home), USERPROFILE=str(self.home)))
            deny = ["urllib.request.urlopen", "memcore.providers.llm.resolve_api_key", "socket.create_connection"]
            deny += ["memcore.ops.nightly." + name for name in ("scan_claude", "scan_antigravity", "scan_codex",
                                                               "scan_dsh", "scan_gemini_takeout", "probe_endpoint_reachable")]
            sentinels = [stack.enter_context(patch(name, side_effect=AssertionError(name))) for name in deny]
            self.cli("init", "--non-interactive")
            self.assertEqual(nightly.run_nightly(v.root, hourly_check=True)["status"], "ingest_disabled")
            for sentinel in sentinels:
                sentinel.assert_not_called()
        policy = resolve_ingest_policy(v)
        self.assertTrue(policy.valid)
        self.assertFalse(policy.enabled or policy.sources or resolve_llm_policy(v).enabled)
        self.assertIsNotNone(policy.default_start_after_ts)
        self.assertFalse(any(load_config(v)["git"].values()))
        self.assertFalse(v.embed_model_dir.exists())
        self.assertTrue(v.runtime_db.is_file() and v.index_db.is_file())
        self.assertEqual(v.ssot_rev_file.read_bytes(), b"0\n")
        self.assertEqual(check_vault_permissions(v)[0], "PASS")
        self.assertEqual(len(re.findall(r"^## [1-9] ", v.profile_md.read_text(encoding="utf-8"), re.M)), 9)
        doc = v.observations_dir / "2026-01-02.md"
        for p in (doc, v.profile_md, v.working_md):
            p.write_bytes(b"keep")
        cfg = v.config_toml.read_bytes()
        self.cli("init", "--enable-ingest", "--sources", "codex")
        self.assertEqual(v.config_toml.read_bytes(), cfg)
        for p in (doc, v.profile_md, v.working_md):
            self.assertEqual(p.read_bytes(), b"keep")
        self.cli("init", "--force", "--enable-ingest", "--sources", "codex", "--start-after", "2026-01-02T00:00:00Z")
        self.assertEqual(doc.read_bytes(), b"keep")
        self.assertEqual(resolve_ingest_policy(v).sources, ("codex",))
        self.assertFalse(resolve_llm_policy(v).enabled)

    def test_interactive_grants(self):
        answers = ["none", "y", "claude", "", "n", "n"]
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=answers), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["init", "--vault", str(self.v.root)]), 0)
        self.assertTrue(resolve_ingest_policy(self.v).enabled)
        self.assertFalse(resolve_llm_policy(self.v).enabled)
        self.assertFalse(any(load_config(self.v)["git"].values()))
        preview = self.cli("onboard", *self.args, "--dry-run")
        self.assertEqual(preview["scheduler_target"], "all")

    def test_models(self):
        source = self.root / "offline"
        manifest = {}
        for name, (remote, digest) in models.MANIFEST.items():
            self.assertEqual(len(digest), 64)
            path = source / remote
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            manifest[name] = remote, hashlib.sha256(name.encode()).hexdigest()
        with patch.object(models, "MANIFEST", manifest):
            self.cli("init", "--model-source", "offline", "--model-dir", str(source))
            self.assertTrue(disk_identity(self.v).fingerprint)
            old = snapshot(self.v.models_dir)
            (source / "tokenizer.json").write_bytes(b"tampered")
            result = self.cli("init", "--model-source", "offline", "--model-dir", str(source), code=1)
            self.assertIn("SHA256", result["reason"])
            self.assertEqual(snapshot(self.v.models_dir), old)
            self.assertEqual(list(self.v.models_dir.iterdir()), [self.v.embed_model_dir])
            for mode, host in (("hf", "huggingface.co"), ("mirror", "hf-mirror.com")):
                with patch("urllib.request.urlopen", side_effect=[io.BytesIO(n.encode()) for n in manifest]) as fetch:
                    models.install_model(VaultPaths.from_dir(self.root / mode), mode)
                    self.assertEqual([c.args[0] for c in fetch.call_args_list], [
                        f"https://{host}/Xenova/bge-small-zh-v1.5/resolve/main/{remote}" for remote, _ in manifest.values()])
        custom = VaultPaths.from_dir(self.root / "custom")
        self.assertTrue(models.install_model(custom, "offline", source, True)["fingerprint"])
        self.assertRaises(ValueError, models.install_model, custom, "hf", None, True)

    def seed_clients(self):
        for path in [self.home / ".claude/settings.json", self.home / ".codex/hooks.json"]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'{ "opaque" : 1.2300, "hooks" : {"SessionStart":[{"hooks":[{"command":"keep"}]}],'
                             b'"Other":[]}, "unrelated": "DO_NOT_RETURN" }\n')
        return path

    def test_clients_merge_and_sandbox(self):
        self.cli("init")
        self.seed_clients()
        args = [*self.args, "--platform", "linux", "--scheduler", "install", "--print-mcp",
                "--python", str(self.root / "my runtime" / "python")]
        before = snapshot(self.root)
        self.cli("onboard", *args, "--dry-run")
        self.assertEqual(snapshot(self.root), before)
        result = self.cli("onboard", *args, "--verify", "--verify-recall")
        self.assertNotIn("DO_NOT_RETURN", str(result))
        self.assertEqual(result["runtime"]["hooks_ok"], 3)
        self.assertEqual(result["codex_trust"][0], "WARN")
        self.assertIn("[hooks.state]", str(result["codex_checklist"]))
        self.assertEqual(result["mcp"]["mcpServers"]["memcore"]["args"],
                         ["-I", "-B", "-m", "memcore.cli", "mcp", "--vault", str(self.v.root)])
        recall = result["recall"]
        self.assertEqual(recall["clients"], dict.fromkeys(clients.CLIENTS, recall["mem_id"]))
        self.assertEqual(snapshot(self.v.root), {k.relative_to(self.v.root.name): v for k, v in before.items()
                                                if k.parts[0] == self.v.root.name})
        self.assertEqual([p.name for p in self.scheduler.iterdir()], ["memcore-daemon.service"])
        self.assertNotIn(b"PYTHONPATH", (self.scheduler / "memcore-daemon.service").read_bytes())
        self.assertEqual(self.cli("onboard", *args)["changed"], [])
        for name in ("claude", "codex"):
            raw = (self.home / (".claude/settings.json" if name == "claude" else ".codex/hooks.json")).read_bytes()
            self.assertIn(b'"opaque" : 1.2300', raw)
            hooks = json.loads(raw)["hooks"]
            self.assertEqual(hooks["Other"], [])
            self.assertEqual(hooks["SessionStart"][0]["hooks"][0]["command"], "keep")
            for ev, count in (("SessionStart", 2), ("UserPromptSubmit", 1)):
                self.assertEqual(len(hooks[ev]), count)
                command = hooks[ev][-1]["hooks"][0]["command"]
                self.assertIn("-I -B -m memcore.cli hook", command)
                self.assertTrue(_matches_hook(command, self.v.root, name, ev))
        agy = json.loads((self.home / ".gemini/config/plugins/memcore/hooks.json").read_bytes())["memcore"]
        for event, timeout in (("SessionStart", 5), ("PreInvocation", 2)):
            self.assertEqual(agy[event][0]["timeout"], timeout)
            self.assertTrue(_matches_hook(agy[event][0]["command"], self.v.root, "antigravity", event))
        for platform in ("windows", "macos", "linux"):
            r = self.cli("onboard", *self.args, "--platform", platform, "--scheduler-target", "all", "--dry-run")
            self.assertIn("nightly", str(r["templates"]))
        script = self.v.root / "bin/agent_hook.py"
        for exists in (False, True):
            if exists:
                script.parent.mkdir()
                script.write_bytes(b"")
            cmd = clients.hook_command(self.v.root, "claude", "SessionStart", installed=False)
            self.assertEqual("agent_hook.py" in cmd, exists)
            self.assertTrue(_matches_hook(cmd, self.v.root, "claude", "SessionStart"))

    def test_rollback_and_drift(self):
        self.cli("init")
        codex = self.seed_clients()
        original = clients.atomic_write_bytes
        for failure in ("settings.json", ".codex", "concurrent", "scheduler"):
            before = {k: val for k, (_, val) in snapshot(self.home).items()}

            def interrupt(path, data):
                if failure in (path.name, path.parent.name):
                    raise OSError("synthetic failure")
                original(path, data)
                if failure == "concurrent" and path.name == "settings.json":
                    codex.write_bytes(b'{"external":true}')

            with patch.object(clients, "atomic_write_bytes", side_effect=interrupt):
                self.cli("onboard", *self.args, "--scheduler", "install", code=1)
            if failure == "concurrent":
                before[codex.relative_to(self.home)] = b'{"external":true}'
            self.assertEqual({k: val for k, (_, val) in snapshot(self.home).items()}, before)
            self.assertFalse((self.home / ".gemini").exists() or self.scheduler.exists())
        codex.write_bytes(b"{invalid")
        before = snapshot(self.home)
        self.cli("onboard", *self.args, code=1)
        self.assertEqual(snapshot(self.home), before)

    def test_preview_and_no_llm(self):
        self.cli("init")
        self.write_log()
        args = ["--after", "2026-01-02T00:00:01Z", "--sources", "claude", "--daily-token-limit", "19000"]
        before = snapshot(self.root)
        with patch("pathlib.Path.home", return_value=self.home), patch.object(
                nightly, "probe_endpoint_reachable", side_effect=AssertionError), patch(
                "urllib.request.urlopen", side_effect=AssertionError), patch(
                "memcore.providers.llm.resolve_api_key", side_effect=AssertionError):
            preview = self.cli("import", *args)
            self.assertEqual(preview["packed_batches"], 1)
            self.assertEqual(preview["llm_endpoint"], "unconfigured")
            self.assertEqual(preview["daily_token_limit"], 19000)
            self.assertFalse(preview["git_policy"]["enabled"])
            self.assertGreater(preview["estimated_tokens"], preview["estimated_chars"])
            self.assertEqual(self.cli("import", *args, "--apply", code=1)["status"], "llm_not_configured")
            for names in ("", "other", "claude,"):
                self.cli("import", "--sources", names, code=1)
        self.assertEqual(snapshot(self.root), before)

    def test_import_resume_and_repeat(self):
        self.cli("init", "--enable-llm", "--llm-base-url", "https://unit.invalid", "--llm-model", "test",
                 "--enable-git", "--git-auto-commit")
        cfg = self.v.config_toml.read_bytes()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.v.root), *args], text=True).strip()

        git("init", "-q", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("config", "core.autocrlf", "false")
        self.assertTrue(git_sync_vault(self.v.root, push=False)["committed"])
        seed = git("rev-parse", "HEAD")
        first = self.write_log("first")
        self.write_log("second", "部署选用本地环境")
        params = build_parser().parse_args(["--vault", str(self.v.root), "--sources", "claude", "--no-daemon",
                                            "--since-days", "0", "--after", "2026-01-02T00:00:01Z",
                                            "--max-chars", "5000", "--apply"])

        def reply(messages):
            system, body = [m["content"] for m in messages]
            if "NLI" in system:
                return '{"verdict":"ENTAILED"}'
            key = re.search(r"=== SESSION (\S+)", body)[1]
            text = "配色采用蓝色" if "first" in key else "部署选用本地环境"
            if "second" in key and fail:
                return "invalid"
            candidate = dict(section="sample", event_date="2026-01-02", memory_type="project_decision",
                             title=text, fact=text, source_id=key, evidence_spans=[dict(turn_idx=0, quote=text)])
            return json.dumps(dict(memory_candidates=[candidate], working_ops=[]))

        model = ScriptedLLMProvider(handler=reply)
        opts = dict(claude_glob=str(first.parent / "*.jsonl"))
        # Each input fits the request planner but the pair exceeds the packing limit.
        for path in first.parent.glob("*.jsonl"):
            with path.open("ab") as f:
                f.write(b"\n" + json.dumps(dict(type="assistant", timestamp="2026-01-02T00:00:02Z",
                                                message=dict(content="a"*2600))).encode())
        os.utime(first.parent / "second.jsonl", (1767312010, 1767312010))
        os.utime(first, (1767312020, 1767312020))
        with patch("memcore.ops.git_sync._push_checked", side_effect=AssertionError) as push:
            params.daily_token_limit = 1
            budget = run_import(params, provider=model, source_overrides=opts)
            self.assertFalse(budget["ok"])
            self.assertFalse(model.calls or nightly._load_cursors_ro(self.v))
            params.daily_token_limit = 200000
            fail = True
            result = run_import(params, provider=model, source_overrides=opts)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["batches_run"], 1)
            self.assertEqual(len(nightly._load_cursors_ro(self.v)), 1)
            fail = False
            retry = run_import(params, provider=model, source_overrides=opts)
            self.assertTrue(retry["ok"], retry)
            self.assertEqual(len(nightly._load_cursors_ro(self.v)), 2)
            count = len(model.calls)
            self.assertTrue(run_import(params, provider=model, source_overrides=opts)["ok"])
            self.assertEqual(len(model.calls), count)
            push.assert_not_called()
        self.assertNotIn("BEFORE_MARKER", str(model.calls))
        self.assertEqual(self.v.config_toml.read_bytes(), cfg)
        doc = (self.v.observations_dir / "2026-01-02.md").read_text(encoding="utf-8")
        self.assertEqual(doc.count("<!-- mem:"), 2)
        self.assertEqual(git("rev-list", "--count", seed + "..HEAD"), "2")
        self.assertEqual(git("show", "HEAD:state/memcore.toml").encode(), cfg.strip())

    def test_isolated_installed_hooks(self):
        import shlex
        import shutil
        import venv
        import memcore

        env = {k: v for k, v in PYTHON_ENV.items() if k != "PYTHONPATH"}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        runtime = self.root / "clean runtime"
        venv.EnvBuilder(with_pip=False).create(runtime)
        py = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

        def run(*args):
            return subprocess.check_output(args, cwd=self.root, env=env, input=b"{}")

        prefix = [str(py), "-I", "-B"]
        site = Path(run(*prefix, "-c", "import sysconfig;print(sysconfig.get_path('purelib'))").decode().strip()).resolve()
        self.assertTrue(site.is_relative_to(runtime.resolve()))
        shutil.copytree(Path(memcore.__file__).parent, site / "memcore", ignore=shutil.ignore_patterns("__pycache__"))
        cmd = [*prefix, "-m", "memcore.cli"]
        flags = ["--vault", str(self.v.root), "--json"]
        run(*cmd, "init", *flags)
        result = json.loads(run(*cmd, "onboard", *flags, "--home-dir", str(self.home), "--verify-recall"))
        self.assertNotIn("PYTHONPATH", str(result["templates"]))
        for path in result["files"]:
            if path.endswith("plugin.json"):
                continue
            cfg = json.loads(Path(path).read_bytes())
            entry = (cfg.get("memcore") or cfg.get("hooks"))["SessionStart"][0]
            command = entry.get("hooks", [entry])[0]["command"]
            argv = shlex.split(command, posix=os.name != "nt")
            if os.name == "nt":
                argv = [a.strip('"') for a in argv]
            self.assertEqual(Path(argv[0]).resolve(), py.resolve())
            self.assertEqual(argv[1:3], prefix[1:3])
            self.assertTrue(json.loads(run(*argv)))

    def test_light_help(self):
        for command in ("init", "onboard", "import", "hook"):
            result = subprocess.run([sys.executable, "-B", "-m", "memcore.cli", command, "--help"],
                                    env=dict(PYTHON_ENV, PYTHONPROFILEIMPORTTIME="1"),
                                    capture_output=True, text=True, encoding="utf-8", check=True)
            self.assertIn("import time:", result.stderr)
            self.assertNotRegex(result.stderr, r"\b(numpy|onnxruntime|tokenizers|socketserver)\b")
