"""MCP catalog, strict argument validation and controlled writes."""

from __future__ import annotations

from dataclasses import dataclass

from memcore.config import VaultPaths, load_config
from memcore.ingest.redact import redact_sensitive_text
from memcore.ops.forget_undo import forget_memory, inspect_forget_impact
from memcore.privacy import contains_private_turn, privacy_policy
from memcore.state.profile_ctl import append_proposal

from . import views
from .errors import PolicyError, error_code
from .protocol import InvalidParams, encode


@dataclass(frozen=True)
class Settings:
    paths: VaultPaths
    use_daemon: bool = True
    allow_forget: bool = False
    allow_retracted_history: bool = False

    @classmethod
    def load(cls, paths, *, use_daemon=True, allow_forget=None, allow_retracted_history=None):
        try:
            cfg = load_config(paths, strict=True)["mcp"]
            if not isinstance(cfg, dict) or any(type(cfg.get(k)) is not bool for k in
                                                ("allow_forget", "allow_retracted_history")):
                raise ValueError
        except (ValueError, OSError, RecursionError):
            return cls(paths, use_daemon)
        return cls(paths, use_daemon,
                   cfg["allow_forget"] if allow_forget is None else allow_forget,
                   cfg["allow_retracted_history"] if allow_retracted_history is None else allow_retracted_history)


def _tool(description, required=(), *, read_only=True, **types):
    schema = dict(type="object", properties={k: {"type": t} for k, t in types.items()},
                  required=list(required), additionalProperties=False)
    return dict(description=description, inputSchema=schema,
                annotations=dict(readOnlyHint=read_only, destructiveHint=False))


TOOLS = {
    "memory_search": _tool("Search current memories. top_k defaults to 3 and is clamped to 1–10. "
                           "Hits are candidates. uncertain=false means no warning, not a confirmed match.",
                           ("query",), query="string", cwd="string", top_k="integer", include_trace="boolean"),
    "memory_timeline": _tool("Filter history by ID, entity or keyword. limit defaults to 20 (1–50).",
                             mem_id="string", entity="string", query="string", limit="integer"),
    "memory_profile": _tool("Read profile sections 1–7 and optionally pending proposals (default true).",
                            include_proposals="boolean"),
    "memory_working": _tool("Read current working Markdown and active items."),
    "memory_propose": _tool("Submit a profile proposal for review.", ("content", "evidence"), read_only=False,
                            content="string", evidence="string", rationale="string", risk="string"),
    "memory_forget": _tool("Preview soft retraction. To confirm, pass confirm=true and the preview digest.",
                           ("mem_id",), read_only=False, mem_id="string", reason="string", confirm="boolean",
                           expected_impact_digest="string"),
}
TOOLS["memory_timeline"]["inputSchema"]["anyOf"] = [
    {"required": [key]} for key in ("mem_id", "entity", "query")
]
TYPES = {"string": str, "boolean": bool, "integer": int}


def _validate(name, args):
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        raise InvalidParams
    schema = TOOLS[name]["inputSchema"]
    fields = schema["properties"]
    for key, value in args.items():
        if key not in fields or type(value) is not TYPES[fields[key]["type"]]:
            raise InvalidParams
    if any(not args.get(k, "").strip() for k in schema["required"]):
        raise InvalidParams
    if name == "memory_timeline" and not any(args.get(k, "").strip() for k in ("mem_id", "entity", "query")):
        raise InvalidParams


def _clean(fields):
    if any(contains_private_turn(s) or not privacy_policy(s).persist for s in fields.values()):
        raise PolicyError("private_content_rejected")
    return {k: redact_sensitive_text(v) for k, v in fields.items()}


def _execute(settings: Settings, name, args):
    paths = settings.paths
    if name == "memory_search":
        return views.search(paths, use_daemon=settings.use_daemon, **args)
    if name == "memory_timeline":
        return views.timeline(paths, allow_retracted_history=settings.allow_retracted_history, **args)
    if name == "memory_profile":
        return views.profile(paths, **args)
    if name == "memory_working":
        return views.working(paths)
    if name == "memory_propose":
        fields = _clean({"rationale": "", "risk": "", **args})
        result = append_proposal(paths.root, **fields, sync_git=True, use_daemon=settings.use_daemon)
    elif name == "memory_forget":
        if not settings.allow_forget:
            raise PolicyError("forget_disabled_by_policy")
        if not args.get("confirm", False):
            return inspect_forget_impact(paths, args["mem_id"])
        reason = _clean({"reason": args.get("reason", "")})["reason"]
        result = forget_memory(paths, args["mem_id"], reason=reason,
                               expected_impact_digest=args.get("expected_impact_digest"),
                               sync_git=True, use_daemon=settings.use_daemon)
    else:
        raise InvalidParams
    # Keep commit internals, diagnostics and unreviewed text off the wire.
    keys = ("ok", "action", "index", "proposal_id", "added", "suppressed", "tx_id", "mem_id",
            "already_retracted", "impact_digest")
    data = {k: result[k] for k in keys if k in result}
    if "git" in result:
        fields = ("ok", "state", "persisted", "committed", "pushed", "retryable", "commit_oid", "skipped_reason")
        data["git"] = {k: result["git"][k] for k in fields if k in result["git"]}
    return data


def call(settings: Settings, name, args):
    _validate(name, args)
    try:
        data = _execute(settings, name, args)
        failed = False
    except Exception as exc:
        data = dict(ok=False, code=error_code(exc))
        failed = True
    return dict(content=[dict(type="text", text=encode(data).decode())], structuredContent=data, isError=failed)
