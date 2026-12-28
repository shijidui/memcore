"""One opt-out policy for collectors, hooks and model requests."""
import json
import re
from typing import Any, NamedTuple


class PrivacyPolicy(NamedTuple):
    retrieve: bool
    persist: bool
    remember: bool
    remote: bool
    log: bool


_PRIV_RE = re.compile(r"别记这轮|不要记这轮|[#＃]私密|[#＃]不记")
_LEAD_PRIV_RE = re.compile(r"^\s*(?:[#＃]私密|[#＃]不记|不要记这轮|别记这轮)")


def privacy_policy(text: str) -> PrivacyPolicy:
    allowed = not _PRIV_RE.search(text or "")
    return PrivacyPolicy(allowed, allowed, allowed, allowed, allowed)


# Match the slicer, NLI citations and the older collector transcript format.
_TURN = re.compile(
    r"(?im)^[ \t]*\[(?:(?:T|CTX-)\d+[^\]\n]*\|[ \t]*(user|assistant|tool)\]"
    r"|\d{4}-\d\d-\d\d(?:[ T][^\]\n]*)?\][ \t]*(boss|AI)[:：])"
)


def _walk_json_private(obj: Any) -> bool:
    if isinstance(obj, str):
        return contains_private_turn(obj)
    if isinstance(obj, list):
        return any(_walk_json_private(item) for item in obj)
    if isinstance(obj, dict):
        # A structured citation is one turn, even if its text imitates another header.
        if (isinstance(obj.get("role"), str)
                and obj["role"].strip().lower() in ("user", "boss")
                and isinstance(obj.get("turn"), str)
                and not privacy_policy(obj["turn"]).remote):
            return True
        return any(_walk_json_private(val) for val in obj.values())
    return False


def contains_private_turn(content: str) -> bool:
    """Check transcript blocks (including JSON-wrapped evidence) independently of summaries."""
    if not content:
        return False
    stripped = content.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            return _walk_json_private(json.loads(stripped))
        except ValueError:
            pass
    if _LEAD_PRIV_RE.match(content):
        return True
    start = None
    for match in _TURN.finditer(content):
        if start is not None and not privacy_policy(content[start:match.start()]).remote:
            return True
        role = (match[1] or match[2]).lower()
        start = match.end() if role in ("user", "boss") else None
    return start is not None and not privacy_policy(content[start:]).remote
