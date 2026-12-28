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
from memcore.ops.remember import remember_memory
from memcore.ops.status import sync_pending
from memcore.ops.tx_git import ConflictError, pending_file, resolve_git_sync_policy, retry_pending_git_sync
from memcore.retrieval.client import health_via_daemon
from memcore.state.profile_ctl import VALID_SECTIONS, approve_proposal, list_proposals, reject_proposal
from memcore.state.profile_edit import parse_profile_sections, update_profile_section
from memcore.storage.locks import FileDriftError
from . import browse, views_ui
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
    "search": (("query",), ("cwd", "top_k", "mode")),
    "timeline": ((), ("mem_id", "entity", "query", "limit")),
    "memories/list": ((), ("status", "memory_type", "entity", "query", "date_from", "date_to", "limit", "cursor")),
    "memories/freshness": (("mem_ids",), ()),
    "memories/create": (("fact",), ("title", "memory_type", "entity_ids", "section", "idempotency_key")),
    "profile/section": (("section", "expected_profile_sha256"), ("body",)),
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
    if route == "profile/section" and "body" not in args:
        raise ValueError
    int_keys = ("top_k", "limit") if route == "memories/create" else ("section", "top_k", "limit")
    for k, v in args.items():
        if k in ("entity_ids", "mem_ids"):
            if type(v) is not list or any(type(item) is not str for item in v):
                raise ValueError
            continue
        if type(v) is not (int if k in int_keys else str):
            raise ValueError
    if any((not args.get(k) if k in ("entity_ids", "mem_ids") else not str(args.get(k, "")).strip()) for k in required):
        raise ValueError
    if route != "memories/create" and "section" in args and args["section"] not in VALID_SECTIONS:
        raise ValueError
    if "mode" in args and args["mode"] not in ("explicit", "hook"):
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
    keys = (
        "ok", "action", "proposal_id", "tx_id", "mem_id", "doc_date", "doc_path",
        "section", "verify_date", "profile_sha256", "idempotent_replay",
        "already_retracted", "already_undone",
    )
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
            return {"not_found": 404, "invalid_data": 400, "privacy_blocked": 400, "vault_busy": 409}.get(code, 500), {"code": code}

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
            raw_checks = run_doctor(paths.root, use_daemon=daemon)
            checks = views_ui.sanitize_doctor_checks(raw_checks)
            counts = {s: sum(c["status"] == s for c in checks) for s in ("PASS", "WARN", "FAIL")}
            pending_props = views.profile(paths)["pending_count"]
            working_cnt = len(views.working(paths)["items"])
            stats = {**views_ui.vault_stats(paths), "pending_proposals": pending_props, "working_count": working_cnt}
            return dict(checks=checks, counts=counts, pending_proposals=pending_props,
                        working_count=working_cnt, git=asdict(resolve_git_sync_policy(paths)),
                        sync_pending=sync_pending(paths), pending_git_tx=pending_file(paths).exists(),
                        vault_stats=stats, capabilities=views_ui.vault_capabilities(paths, use_daemon=daemon),
                        clients=views_ui.detect_client_configs(paths))
        if route == "search":
            return views_ui.search_with_diagnostics(
                paths, args["query"], cwd=args.get("cwd", ""), top_k=args.get("top_k", 10),
                mode=args.get("mode", "explicit"), use_daemon=daemon,
            )
        if route == "memories/list":
            return browse.browse_memories(
                paths, allow_retracted_history=self.settings.allow_retracted_history, **args,
            )
        if route == "memories/freshness":
            return browse.check_memory_freshness(
                paths, args["mem_ids"], allow_retracted_history=self.settings.allow_retracted_history,
            )
        if route == "timeline":
            return views.timeline(paths, **args, allow_retracted_history=self.settings.allow_retracted_history)
        if route == "profile":
            data = views.profile(paths, include_version=True, include_proposals=False)
            data["proposals"] = []
            data["sections"] = []
            if paths.profile_md.is_file():
                raw_bytes = paths.profile_md.read_bytes()
                page = list_proposals(paths.root)
                if page["profile_sha256"] != data["profile_sha256"]:
                    raise ConflictError("profile_version_conflict")
                data["proposals"] = [{k: row[k] for k in views.PROPOSAL_FIELDS} for row in page["proposals"]]
                data["sections"] = parse_profile_sections(raw_bytes.decode("utf-8"))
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
        if route == "memories/create":
            result = remember_memory(
                paths, args["fact"], title=args.get("title", ""), memory_type=args.get("memory_type", "fact"),
                entity_ids=args.get("entity_ids", []), section=args.get("section", "样本"),
                idempotency_key=args.get("idempotency_key", ""), **options,
            )
        elif route == "profile/section":
            result = update_profile_section(
                paths, args["section"], args["body"],
                expected_profile_sha256=args["expected_profile_sha256"], **options,
            )
        elif route.startswith("proposals/"):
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
