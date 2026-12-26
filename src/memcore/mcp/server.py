"""Single-session, synchronous MCP server over stdin/stdout."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import sys

from memcore import VaultPaths, __version__
from . import protocol, tools, views
from .protocol import InvalidParams, VERSIONS
from .tools import Settings

RESOURCES = {
    "memcore://profile": "Profile",
    "memcore://working": "Working",
}


class Server:
    def __init__(self, settings: Settings):
        self.settings = settings

    def dispatch(self, method: str, params: dict):
        if method == "initialize":
            version = params.get("protocolVersion", VERSIONS[0])
            if not isinstance(version, str):
                raise InvalidParams
            return dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                        capabilities={"tools": {}, "resources": {}},
                        serverInfo={"name": "memcore", "version": __version__})
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [dict(name=k, **v) for k, v in tools.TOOLS.items()]}
        if method == "tools/call":
            return tools.call(self.settings, params.get("name"), params.get("arguments", {}))
        if method == "resources/list":
            return {"resources": [dict(uri=k, name=v, mimeType="text/markdown") for k, v in RESOURCES.items()]}
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or uri not in RESOURCES:
                raise InvalidParams
            text = views.resource(self.settings.paths, uri)
            return {"contents": [dict(uri=uri, mimeType="text/markdown", text=text)]}
        return None

    def serve(self, source, sink):
        with redirect_stdout(sys.stderr):
            for prefixed, body, failure in protocol.frames(source):
                try:
                    reply = failure or protocol.respond(body, self.dispatch)
                    if reply is not None:
                        protocol.write(sink, reply, prefixed)
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as exc:
                    print(f"memcore mcp: {type(exc).__name__}", file=sys.stderr)
                    protocol.write(sink, protocol.error(-32603), prefixed)


def parse_settings(argv=None):
    parser = argparse.ArgumentParser(prog="memcore mcp", description=__doc__, allow_abbrev=False)
    parser.add_argument("--vault", metavar="PATH")
    parser.add_argument("--no-daemon", action="store_true")
    for flag in ("allow-forget", "allow-retracted-history"):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--" + flag, action="store_true", default=None)
        group.add_argument("--no-" + flag, dest=flag.replace("-", "_"), action="store_false")
    args = parser.parse_args(argv)
    return Settings.load(VaultPaths.from_dir(args.vault), use_daemon=not args.no_daemon,
                         allow_forget=args.allow_forget, allow_retracted_history=args.allow_retracted_history)


def main(argv=None):
    Server(parse_settings(argv)).serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0
