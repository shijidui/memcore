"""Secret, PII, HTTP header, URL token, IPv4, and privacy-keyword redaction before LLM ingest.

Protects version strings (e.g. `v1.5.0`, `3.14.8`) and loopback `127.0.0.1` from false redaction,
and hard-strips `#私密` / `别记这轮` user turns together with the immediately following AI reply.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from memcore.privacy import privacy_policy

if TYPE_CHECKING:
    from memcore.ingest.slicer import Turn

STRUCTURED = re.compile(
    r"""(?i)(?<![?&\w])(["']?([\w-]*(?:password|passwd|api[_-]?key|secret|token))["']?[ \t]*:[ \t]*)"""
    r"""("(?:\\.|[^"\\])*"|'(?:''|[^'])*'|[^\s,}\]"']+)"""
)

# 7 core secret patterns + apik & env secret assignments
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
OPENAI_SK_RE = re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{20,}\b")
GITHUB_PAT_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")
AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
GOOGLE_API_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")
SLACK_TOK_RE = re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")
BEARER_RE = re.compile(r"(\bBearer\s+)[A-Za-z0-9._\-+/=]{12,}", re.IGNORECASE)
APIK_RE = re.compile(r"\bapik:[A-Za-z0-9_:-]{8,}")
NON_SECRET_ENV_KEYS: frozenset[str] = frozenset(
    {"PWD", "OLDPWD", "BYPASS", "COMPASS", "PASSTHROUGH", "PASS_COUNT", "PASS_RATE",
     "MAX_TOKEN", "PROMPT_TOKEN", "COMPLETION_TOKEN", "CACHE_HIT_TOKEN", "TOKEN_COUNT", "TOKEN_LIMIT"}
)
ENV_PASS_ASSIGN_RE = re.compile(
    r'(?i)(?<![?&])\b([A-Z0-9_]*(?:PASSWORD|PASSWD|(?<!BY)(?<!COM)PASS(?!THROUGH)|(?<!OLD)_PWD)[A-Z0-9_]*)(\s*[:=]\s*)(?:(")([^"\r\n]+)(")|(\')([^\'\r\n]+)(\')|([^\s"\'&]+))'
)
ENV_SECRET_ASSIGN_RE = re.compile(
    r'(?i)(?<![?&])\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET)[A-Z0-9_]*)([ \t]*[:=][ \t]*)(?:(")([^"\r\n]{4,})(")|(\')([^\'\r\n]{4,})(\')|([^\s"\'&]{4,}))'
)

# HTTP headers (line-anchored & inline curl -H/--header) & URL query tokens
AUTH_HEADER_RE = re.compile(
    # Match a physical line start, including bare CR, or the body of a cited turn.
    r"(?im)(?:^|(?<=\r))((?:\[(?:T|CTX-)\d+ \| [^\]\r\n]*\])?[^\S\r\n]*"
    r"(?:Authorization|Cookie|Set-Cookie|X-Api-Key|X-Auth-Token)[^\S\r\n]*:\s*)[^\r\n]+"
)
CURL_HEADER_RE = re.compile(
    r'(?i)((?:-H|--header)\s+)(["\'])(\s*(?:Authorization|Cookie|Set-Cookie|X-Api-Key|X-Auth-Token)\s*:\s*)([^"\'\r\n]+)(\2)'
)
URL_SENSITIVE_PARAM_RE = re.compile(
    r"([?&](?:x-amz-signature|x-amz-credential|x-amz-security-token|ossaccesskeyid|expires|x-oss-signature|token|key|api_key|apikey|sig|signature|auth|secret|access_token|password|passwd|pass|pwd)=)([^&\s\"'<>]+)",
    re.IGNORECASE,
)

# PII: Mainland China phone, email, SSH key paths, non-loopback IPv4
CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[\-\s]?)?(1[3-9]\d{9})(?!\d)")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
SSH_KEY_PATH_RE = re.compile(
    r"(?:~|/[^\s'\"]+)/(?:\.ssh/id_(?:rsa|ed25519|ecdsa|dsa)|[^\s'\"]+\.pem)\b"
)

# Strict IPv4 candidate: 4 dot-separated decimal octets not preceded by version marker or digit/dot
IPV4_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])"
)
VERSION_CONTEXT_RE = re.compile(
    r"(?:version|ver\.?|release|python|node|llvm|gcc|clang|cmake|glibc|kernel|tag)\s*[:=]?\s*$",
    re.IGNORECASE,
)


def _replace_ipv4(match: re.Match[str]) -> str:
    octets = [int(match.group(i)) for i in range(1, 5)]
    if any(o > 255 for o in octets):
        return match.group(0)
    # Never redact loopback (127.0.0.0/8) or unspecified (0.0.0.0)
    if octets[0] == 127 or octets == [0, 0, 0, 0]:
        return match.group(0)
    # Guard against 4-part version strings preceded by version labels (e.g., "version 1.2.3.4")
    prefix = match.string[max(0, match.start() - 24) : match.start()]
    if VERSION_CONTEXT_RE.search(prefix):
        return match.group(0)
    return "[REDACTED_IP]"


def _prose_token(match: re.Match[str], key: str, value: str) -> bool:
    """Preserve unquoted Chinese prose after inline labels, not standalone YAML fields."""
    if key.upper() != "TOKEN" or not re.fullmatch(r"[\u3400-\u9fff]+", value):
        return False
    prefix = match.string[match.string.rfind("\n", 0, match.start()) + 1:match.start()]
    return bool(re.search(r"[\u3400-\u9fff]", prefix)) and match[0][0] not in "\"'"


def _replace_structured(match: re.Match[str]) -> str:
    if match[2].upper() in NON_SECRET_ENV_KEYS:
        return match[0]
    if _prose_token(match, match[2], match[3]):
        return match[0]
    return match[1] + '"[REDACTED_SECRET]"'


def _replace_env_secret(match: re.Match[str]) -> str:
    key, sep = match.group(1), match.group(2)
    key_up = key.upper()
    if key_up in NON_SECRET_ENV_KEYS or key_up.endswith(("_DIR", "_PATH")):
        return match.group(0)
    if sep.strip() == ":" and _prose_token(match, key, match.group(9) or ""):
        return match[0]
    if match.group(3):
        return f'{key}{sep}"[REDACTED_SECRET]"'
    if match.group(6):
        return f"{key}{sep}'[REDACTED_SECRET]'"
    return f"{key}{sep}[REDACTED_SECRET]"


def redact_sensitive_text(text: str) -> str:
    """Redact secrets, HTTP auth headers, URL tokens, phone numbers, emails, SSH key paths, and IPv4."""
    if not text:
        return ""
    out = PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = CURL_HEADER_RE.sub(r"\1\2\3[REDACTED_HEADER]\5", out)
    out = AUTH_HEADER_RE.sub(r"\1[REDACTED_HEADER]", out)
    out = BEARER_RE.sub(r"\1[REDACTED_TOKEN]", out)
    out = OPENAI_SK_RE.sub("[REDACTED_API_KEY]", out)
    out = GITHUB_PAT_RE.sub("[REDACTED_TOKEN]", out)
    out = AWS_KEY_RE.sub("[REDACTED_AWS_KEY]", out)
    out = GOOGLE_API_RE.sub("[REDACTED_API_KEY]", out)
    out = SLACK_TOK_RE.sub("[REDACTED_TOKEN]", out)
    out = APIK_RE.sub("[REDACTED_API_KEY]", out)
    out = URL_SENSITIVE_PARAM_RE.sub(r"\1[REDACTED]", out)
    out = STRUCTURED.sub(_replace_structured, out)
    out = ENV_PASS_ASSIGN_RE.sub(_replace_env_secret, out)
    out = ENV_SECRET_ASSIGN_RE.sub(_replace_env_secret, out)
    out = SSH_KEY_PATH_RE.sub("[REDACTED_SSH_KEY_PATH]", out)
    out = EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    out = CN_PHONE_RE.sub("[REDACTED_PHONE]", out)
    out = IPV4_CANDIDATE_RE.sub(_replace_ipv4, out)
    return out


def _redact_record(record: dict) -> bool:
    """Redact a decoded working record only after its field names are checked."""
    for key, value in record.items():
        if isinstance(value, str):
            record[key] = redact_sensitive_text(value)
        elif key in ("entity_ids", "ent") and isinstance(value, list) and all(isinstance(x, str) for x in value):
            record[key] = [redact_sensitive_text(x) for x in value]
        elif key != "pinned" or not isinstance(value, bool):
            return False
    return True


def _redact_working_prompt(body: dict) -> str | None:
    """Handle working_verifier.judge without weakening arbitrary JSON key redaction."""
    old, change, evidence = body["old"], body["change"], body["evidence"]
    common = {"item_id", "section", "topic", "summary", "entity_ids", "pinned"}
    if not (isinstance(change, dict) and change.keys() <= common | {"op", "resolution_note"}
            and (old is None or isinstance(old, dict)
                 and old.keys() == common | {"status", "created_at", "updated_at"})
            and isinstance(evidence, list) and all(isinstance(x, str) for x in evidence)):
        return None
    if not _redact_record(change) or (old is not None and not _redact_record(old)):
        return None
    body["evidence"] = [redact_sensitive_text(x) for x in evidence]
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _redact_history(text: str) -> str:
    """Stage 1 includes one JSON line between an optional entity hint and the transcript."""
    hint, _, rest = text.partition("\n")
    if not hint.startswith("允许实体ID: "):
        hint, rest = "", text
    line, sep, transcript = rest.partition("\n")
    if not line.startswith("活跃项: "):
        return redact_sensitive_text(text)
    try:
        body = json.loads(line.removeprefix("活跃项: "))
    except ValueError:
        return redact_sensitive_text(text)
    required = {"id", "sec", "topic", "summary"}
    if not isinstance(body, dict) or body.keys() != {"items"} or not isinstance(body["items"], list):
        return redact_sensitive_text(text)
    for row in body["items"]:
        if not isinstance(row, dict) or not required <= row.keys() <= required | {"ent", "pinned"}:
            return redact_sensitive_text(text)
        if not _redact_record(row):
            return redact_sensitive_text(text)
    prefix = redact_sensitive_text(hint) + "\n" if hint else ""
    history = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return prefix + "活跃项: " + history + sep + redact_sensitive_text(transcript)


def redact_prompt_content(text: str) -> str:
    """Redact known JSON fields before escaping quotes and line breaks for transport."""
    if text.startswith(("活跃项: ", "允许实体ID: ")):
        return _redact_history(text)
    if not text.lstrip().startswith("{"):
        return redact_sensitive_text(text)
    try:
        body = json.loads(text)
    except ValueError:
        return redact_sensitive_text(text)
    if body.keys() == {"old", "change", "evidence"}:
        return _redact_working_prompt(body) or redact_sensitive_text(text)
    # Keep the normal secret-key rules for arbitrary JSON outside this schema.
    if not (body.keys() == {"window", "evidence", "candidate"}
            and isinstance(body["window"], list) and all(isinstance(x, str) for x in body["window"])
            and isinstance(body["candidate"], dict)
            and body["candidate"].keys() == {"memory_type", "title", "fact"}
            and isinstance(body["evidence"], list)
            and all(isinstance(e, dict) and e.keys() == {"role", "turn"} for e in body["evidence"])):
        return redact_sensitive_text(text)
    for record in [body["candidate"], *body["evidence"]]:
        for key, value in record.items():
            if not isinstance(value, str):
                return redact_sensitive_text(text)
            record[key] = redact_sensitive_text(value)
    body["window"] = [redact_sensitive_text(x) for x in body["window"]]
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def filter_and_redact_turns(turns: list[Turn]) -> tuple[list[Turn], int]:
    """Strip `#私密` / `别记这轮` user turns & all following non-user turns until next user turn.

    Returns `(clean_turns, skipped_private_turn_count)`.
    """
    from memcore.ingest.slicer import Turn

    cleaned: list[Turn] = []
    skipped = 0
    skipping_private_turn = False

    for t in turns:
        is_user = (t.role or "").strip().lower() in ("user", "boss")
        if is_user:
            if not privacy_policy(t.text or "").remember:
                skipped += 1
                skipping_private_turn = True
                continue
            skipping_private_turn = False
        elif skipping_private_turn:
            skipped += 1
            continue
        cleaned.append(
            Turn(
                line_no=t.line_no,
                ts=t.ts,
                role="user" if is_user else t.role,
                text=redact_sensitive_text(t.text),
            )
        )
    return cleaned, skipped
