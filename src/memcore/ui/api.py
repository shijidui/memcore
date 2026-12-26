"""Transport-independent dispatch. The HTTP boundary authenticates before dispatch."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import threading

from memcore.config import VaultPaths
from memcore.doctor import run_doctor
from memcore.ingest.redact import redact_sensitive_text
from memcore.mcp import views
from memcore.mcp.errors import error_code
from memcore.ops.forget_undo import forget_memory, inspect_forget_impact, undo_transaction
from memcore.ops.status import sync_pending
from memcore.ops.tx_git import ConflictError, pending_file, resolve_git_sync_policy, retry_pending_git_sync
from memcore.retrieval.client import health_via_daemon
from memcore.state.profile_ctl import VALID_SECTIONS, approve_proposal, list_proposals, reject_proposal
from memcore.storage.locks import FileDriftError
from .auth import Session


@dataclass(frozen=True)
class Settings:
    paths: VaultPaths
    use_daemon: bool = True
    allow_retracted_history: bool = False


# Required and optional keys. Model or browser inputs never control service settings.
PROPOSAL = ("proposal_id", "expected_profile_sha256")
ROUTES = {
    "health": ((), ()), "overview": ((), ()), "profile": ((), ()), "working": ((), ()),
    "search": (("query",), ("cwd", "top_k")),
    "timeline": ((), ("mem_id", "entity", "query", "limit")),
    "proposals/approve": ((*PROPOSAL, "section"), ("custom_text",)),
    "proposals/reject": (PROPOSAL, ("reason",)),
    "forget/preview": (("mem_id",), ()),
    "forget": (("mem_id", "expected_impact_digest"), ("reason",)),
    "undo/list": ((), ()), "undo": (("tx_id",), ()),
    "git/retry": ((), ()), "shutdown": ((), ()),
}


def _validate(route, args):
    required, optional = ROUTES[route]
    if not isinstance(args, dict) or args.keys() - set(required + optional):
        raise ValueError
    for k, v in args.items():
        if type(v) is not (int if k in ("section", "top_k", "limit") else str):
            raise ValueError
    if any(not str(args.get(k, "")).strip() for k in required):
        raise ValueError
    if "section" in args and args["section"] not in VALID_SECTIONS:
        raise ValueError
    if len(args.get("custom_text", "").splitlines()) > 1:
        raise ValueError


def _undo_list(paths):
    path = paths.state_dir / "undo_log.jsonl"
    rows = []
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    entry = json.loads(line)
                    row = {k: entry.get(k, "") for k in ("tx_id", "mem_id", "doc_path", "ts", "undone_at")}
                    if not all(isinstance(v, str) for v in row.values()):
                        raise ValueError
                    rows.append(dict(row, undone=bool(entry.get("undone"))))
    return {"items": rows[::-1]}


def _write_summary(result):
    keys = ("ok", "action", "proposal_id", "tx_id", "mem_id", "already_retracted", "already_undone")
    data = {k: result[k] for k in keys if k in result}
    git = result.get("git", {"state": "unchanged", "committed": False, "pushed": False})
    fields = ("ok", "state", "status", "persisted", "committed", "pushed", "retryable", "skipped_reason", "commit_oid")
    data["git"] = {k: git[k] for k in fields if k in git}
    return data


class UIApp:
    def __init__(self, settings: Settings, idle_seconds=900):
        self.settings = settings
        self.paths = settings.paths
        self.session = Session(idle_seconds)
        self.stopping = threading.Event()

    def dispatch(self, path: str, args: dict) -> tuple[int, dict]:
        route = path.removeprefix("/api/")
        if not path.startswith("/api/") or route not in ROUTES:
            return 404, {"code": "not_found"}
        try:
            _validate(route, args)
            return 200, self._execute(route, args)
        except (ConflictError, FileDriftError) as exc:
            return 409, {"code": error_code(exc)}
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc).startswith("Undo conflict"):
                return 409, {"code": "undo_conflict"}
            code = error_code(exc)
            return {"not_found": 404, "invalid_data": 400, "vault_busy": 409}.get(code, 500), {"code": code}

    def _execute(self, route, args):
        paths = self.paths
        daemon = self.settings.use_daemon
        if route == "health":
            status = "disabled"
            if daemon:
                status = "online" if health_via_daemon(paths.sock_path, timeout=.2) else "offline"
            return dict(daemon=status, index=paths.index_db.is_file(), pending_git_tx=pending_file(paths).exists(),
                        idle_seconds=math.ceil(self.session.remaining()))
        if route == "overview":
            checks = [{"name": name, "status": status} for name, status, _ in run_doctor(paths.root)]
            counts = {s: sum(c["status"] == s for c in checks) for s in ("PASS", "WARN", "FAIL")}
            return dict(checks=checks, counts=counts, pending_proposals=views.profile(paths)["pending_count"],
                        working_count=len(views.working(paths)["items"]), git=asdict(resolve_git_sync_policy(paths)),
                        sync_pending=sync_pending(paths), pending_git_tx=pending_file(paths).exists())
        if route == "search":
            return views.search(paths, **args, explain=True, use_daemon=daemon)
        if route == "timeline":
            return views.timeline(paths, **args, allow_retracted_history=self.settings.allow_retracted_history)
        if route == "profile":
            data = views.profile(paths, include_version=True, include_proposals=False)
            data["proposals"] = []
            if paths.profile_md.is_file():
                page = list_proposals(paths.root)
                if page["profile_sha256"] != data["profile_sha256"]:
                    raise ConflictError("profile_version_conflict")
                data["proposals"] = [{k: row[k] for k in views.PROPOSAL_FIELDS} for row in page["proposals"]]
            return data
        if route == "working":
            return views.working(paths)
        if route == "forget/preview":
            return inspect_forget_impact(paths, args["mem_id"])
        if route == "undo/list":
            return _undo_list(paths)
        if route == "shutdown":
            self.stopping.set()
            return {"ok": True}
        options = dict(sync_git=True, use_daemon=daemon)
        reason = redact_sensitive_text(args.get("reason", ""))
        if route.startswith("proposals/"):
            options.update({k: args[k] for k in PROPOSAL})
            if route == "proposals/approve":
                result = approve_proposal(paths.root, section_num=args["section"],
                                          custom_text=redact_sensitive_text(args.get("custom_text", "").strip()), **options)
            else:
                result = reject_proposal(paths.root, reason=reason, embed=daemon, **options)
        elif route == "forget":
            result = forget_memory(paths, args["mem_id"], reason=reason,
                                   expected_impact_digest=args["expected_impact_digest"], **options)
        elif route == "undo":
            result = undo_transaction(paths, args["tx_id"], **options)
        elif route == "git/retry":
            git = retry_pending_git_sync(paths)
            if git.get("status") in ("draft_conflict", "staged_changes"):
                raise ConflictError(git["status"])
            result = {"ok": git["ok"], "git": git}
        else:
            raise ValueError
        return _write_summary(result)
