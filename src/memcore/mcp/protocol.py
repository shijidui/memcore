"""Bounded binary stdio framing and JSON-RPC envelopes."""

from __future__ import annotations

import json
import sys
from typing import BinaryIO

MAX_BYTES = 1_048_576
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MESSAGES = {
    -32700: "Parse error",
    -32600: "Invalid Request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}


class InvalidParams(ValueError):
    pass


def error(code, request_id=None, message=None):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message or MESSAGES[code]}}


def _length(stream: BinaryIO, first: bytes) -> int:
    value = first.split(b":", 1)[1].strip()
    if not value.isdigit() or len(value) > 20:
        raise ValueError
    remaining = 8192 - len(first)
    while remaining > 0:
        line = stream.readline(remaining)
        if line in (b"\r\n", b"\n"):
            return int(value)
        if not line.endswith(b"\n") or b":" not in line or line.lower().startswith(b"content-length:"):
            break
        remaining -= len(line)
    raise ValueError


def frames(stream: BinaryIO):
    """Yield (length-prefixed, payload, framing error). Drain excess in fixed-size chunks."""
    too_large = error(-32600, message="Request exceeds 1 MiB")
    while first := stream.readline(MAX_BYTES + 2):
        if first.lower().startswith(b"content-length:"):
            try:
                size = _length(stream, first)
            except ValueError:
                yield True, None, error(-32700)
                return  # No trustworthy boundary for the next request.
            if size > MAX_BYTES:
                yield True, None, too_large
                while size:
                    data = stream.read(min(65536, size))
                    if not data:
                        return
                    size -= len(data)
                continue
            body = stream.read(size)
            if len(body) != size:
                yield True, None, error(-32700)
                return
            yield True, body, None
        elif len(first.removesuffix(b"\n").removesuffix(b"\r")) > MAX_BYTES:
            yield False, None, too_large
            while first and not first.endswith(b"\n"):
                first = stream.readline(65536)
        else:
            yield False, first, None


def encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def write(stream: BinaryIO, reply: dict, prefixed: bool):
    body = encode(reply)
    if prefixed:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _reject_constant(value):
    raise ValueError


def respond(body: bytes, dispatch):
    try:
        request = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return error(-32700)
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return error(-32600)
    if "id" not in request:
        return None  # Notifications cannot execute tools, even with valid call parameters.
    rid = request["id"]
    if type(rid) not in (int, str):
        return error(-32600)
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(-32602, rid)
    try:
        result = dispatch(request["method"], params)
    except InvalidParams:
        return error(-32602, rid)
    except Exception as exc:
        print(f"memcore mcp: {type(exc).__name__}", file=sys.stderr)
        return error(-32603, rid)
    if result is None:
        return error(-32601, rid)
    return {"jsonrpc": "2.0", "id": rid, "result": result}
