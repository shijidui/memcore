"""Receive this script on stdin in an empty directory outside the checkout."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

IDENTITY = """
import memcore, sys, sysconfig
from importlib.util import find_spec
from pathlib import Path
from memcore.version import SOURCE_VERSION
site = Path(sysconfig.get_path("purelib")).resolve()
assert site.name == "site-packages" and site.is_relative_to(Path(sys.prefix).resolve())
assert Path(memcore.__file__).resolve() == site / "memcore" / "__init__.py"
assert memcore.__version__ == SOURCE_VERSION == "0.6.0"
heavy = {"numpy", "onnxruntime", "tokenizers"}
assert not heavy.intersection(sys.modules)
"""
CORE = IDENTITY + """
import memcore.hooks.cli
from memcore.cli import main
assert "socketserver" not in sys.modules
assert all(find_spec(name) is None for name in heavy)
code = main()
assert not heavy.intersection(sys.modules)
raise SystemExit(code)
"""
PYTHON = [sys.executable, "-I", "-B", "-X", "utf8"]


def ui(command):
    def request(path, data=None, session=None, expected=200):
        headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{url.port}"}
        if session:
            headers["X-MemCore-Session"] = session
        conn = http.client.HTTPConnection("127.0.0.1", url.port, timeout=10)
        try:
            conn.request("GET" if data is None else "POST", path, json.dumps(data) if data else None, headers)
            response = conn.getresponse()
            assert response.status == expected, (path, response.status)
            return response.read()
        finally:
            conn.close()

    with subprocess.Popen(command, stdout=subprocess.PIPE) as server:
        try:
            url = urlsplit(server.stdout.readline().decode().strip())
            assert url.hostname == "127.0.0.1" and url.fragment.startswith("token=")
            for path in ("/", "/static/styles.css", "/static/app.js"):
                assert request(path).strip()
            body = {"token": url.fragment[6:]}
            session = json.loads(request("/api/session", body))["session"]
            assert session
            request("/api/session", body, expected=403)
            assert json.loads(request("/api/shutdown", {}, session))["ok"]
            assert server.wait(timeout=15) == 0
        finally:
            if server.poll() is None:
                server.kill()


def smoke(root):
    home, scheduler = root / "home", root / "scheduler"
    home.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home))

    def command(action, *args):
        return [*PYTHON, "-c", CORE, action, "--vault", str(root / "vault"), *map(str, args)]

    def run(action, *args, frames=b""):
        proc = subprocess.run(command(action, *args), input=frames, capture_output=True, timeout=45)
        if proc.returncode != 0:
            out = proc.stdout.decode("utf-8", "replace")
            err = proc.stderr.decode("utf-8", "replace")
            raise AssertionError(f"{action} failed (rc={proc.returncode})\nSTDOUT:\n{out}\nSTDERR:\n{err}")
        return proc.stdout

    assert json.loads(run("init", "--json"))["ok"]
    setup = json.loads(run("onboard", "--verify-recall", "--installed", "--home-dir", home,
                           "--scheduler-dir", scheduler, "--scheduler", "install", "--json"))
    assert setup["ok"] and setup["recall"]["ok"] and len(setup["recall"]["clients"]) == 3
    assert setup["scheduler_files"]
    assert b"[PASS] sqlite-index" in run("doctor", "--no-daemon")
    methods = [("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "smoke", "version": "1"}}),
               ("tools/list", {}), ("resources/read", {"uri": "memcore://profile"})]
    lines = [dict(jsonrpc="2.0", id=i, method=m, params=p) for i, (m, p) in enumerate(methods, 1)]
    lines.insert(1, dict(jsonrpc="2.0", method="notifications/initialized"))
    frames = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    replies = [json.loads(line) for line in run("mcp", "--no-daemon", frames=frames).splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    init, listing, read = [r["result"] for r in replies]
    assert init["serverInfo"]["name"] == "memcore" and listing["tools"]
    assert read["contents"][0]["uri"] == "memcore://profile" and read["contents"][0]["text"]
    ui(command("ui", "--no-open", "--no-daemon", "--idle-minutes", "1"))


if __name__ == "__main__":
    assert not any(Path.cwd().iterdir())
    exec(IDENTITY)
    if sys.argv[1] == "A":
        assert all(find_spec(name) is None for name in heavy)
        with tempfile.TemporaryDirectory() as tmp:
            smoke(Path(tmp))
    else:
        assert sys.argv[1] == "B" and all(find_spec(name) is not None for name in heavy)
        subprocess.run([*PYTHON, "-c", IDENTITY], check=True)
