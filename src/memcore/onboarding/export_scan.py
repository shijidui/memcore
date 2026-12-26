"""Fail-closed checks shared by the snapshot, wheel and log gates."""
from __future__ import annotations

import hashlib
import io
import re
import stat
import zlib
from email.parser import Parser
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from memcore.onboarding import SetupError
from memcore.version import SOURCE_VERSION

BUILTIN = re.compile(
    r"/(?:Users|home)/[^\s/]+|[A-Z]:[\\/]+Users[\\/]+[^\s\\/]+"
    r"|personal_" r"life|Personal" r"LifeAdapter|life_cli_" r"patcher|patch-" r"life-cli"
    r"|sk-(?:proj-)?[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{3,}"
    r"|BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY", re.I)
TEXT = {".py", ".md", ".toml", ".yml", ".yaml", ".json", ".html", ".css", ".js", ".txt", ".gitignore"}
ASSETS = {"memcore/ui/static/" + name for name in ("index.html", "styles.css", "app.js")}
DIST = f"memcore-{SOURCE_VERSION}.dist-info"


def validate_name(name, *, wheel=False):
    parts = name.split("/")
    if (any(c in name for c in "\\:") or any(ord(c) < 32 for c in name)
            or any(not p or p.endswith((" ", ".")) or p.lower() == ".git" or p.lower().startswith(".env")
                   for p in parts)):
        raise SetupError("Unsafe file path")
    if wheel and name in {f"{DIST}/{n}" for n in ("METADATA", "WHEEL", "RECORD")}:
        return
    path = PurePosixPath(name)
    if path.name not in {"LICENSE", ".gitignore"} and path.suffix not in TEXT:
        raise SetupError("Unexpected file type")


def decode(data):
    if b"\0" in data:
        raise SetupError("Binary data rejected")
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise SetupError("Non-UTF-8 data rejected") from None


class Scanner:
    def __init__(self, blocklist_path, allow_public_handles=()):
        self.rules = []
        try:
            lines = Path(blocklist_path).read_text(encoding="utf-8").removeprefix("\ufeff").splitlines()
            for line in lines:
                rule = line.strip()
                if not rule or rule.startswith("#"):
                    continue
                regex = rule.startswith("re:")
                expr = rule[3:] if regex else re.escape(rule)
                if not expr.strip():
                    raise SetupError("Empty expression")
                self.rules.append((re.compile(expr, re.I), regex))
        except (TypeError, OSError, ValueError, re.error, OverflowError, RecursionError):
            raise SetupError("Unreadable or invalid blocklist") from None
        if not self.rules:
            raise SetupError("Empty blocklist")
        self.handles = set()
        for handle in allow_public_handles:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", handle):
                raise SetupError("Invalid public handle")
            self.handles.add(handle.lower())

    def _public_spans(self, text, surface):
        # Only the handle itself is public, never a whole line, URL or regex match.
        if not self.handles or surface == "path":
            return set()
        if surface == "identity":
            name = text.removesuffix("@users.noreply.github.com")
            return {(0, len(name))} if name.lower() in self.handles else set()
        pattern = (r'(?im)(?:https://github\.com/|^Copyright \(c\) \d{4} |^Author: |'
                   r'^authors = \[\{name = ")([a-z0-9-]+)(?=/|"\}\]|[ \t]*\r?$)')
        spans = {m.span(1) for m in re.finditer(pattern, text) if m[1].lower() in self.handles}
        if surface == "exporter":
            for m in re.finditer(r'(?m)^PUBLIC = "([a-zA-Z0-9-]+)"\r?$', text):
                if m[1].lower() in self.handles:
                    spans.add(m.span(1))
        return spans

    def check(self, text, surface):
        if BUILTIN.search(text):
            raise SetupError(f"Built-in rule matched on {surface}")
        spans = None
        for pattern, regex in self.rules:
            for hit in pattern.finditer(text):
                if spans is None:
                    spans = self._public_spans(text, surface)
                if regex or not any(a <= hit.start() and hit.end() <= b for a, b in spans):
                    raise SetupError(f"Blocklist matched on {surface}")


def scan_log_text(text, blocklist_path, allow_public_handles=()):
    Scanner(blocklist_path, allow_public_handles).check(text, "log")
    return {"specified_rules_zero_hits": True, "manual_review_required": True}


def verify_wheel(wheel_path, blocklist_path, allow_public_handles=(), *, expected_sha256=None):
    return check_archive(wheel_path, Scanner(blocklist_path, allow_public_handles), expected_sha256)


def check_archive(wheel_path, scanner, expected_sha256):
    data = Path(wheel_path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise SetupError("Wheel SHA256 mismatch")
    members = set()
    metadata = None
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            scanner.check(decode(archive.comment), "wheel")
            for item in archive.infolist():
                name = item.orig_filename
                scanner.check(name, "path")
                validate_name(name, wheel=True)
                if (item.filename != name or name in members
                        or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
                    raise SetupError("Unsafe or duplicate wheel entry")
                members.add(name)
                scanner.check(decode(item.comment), "wheel")
                body = decode(archive.read(item))
                scanner.check(body, "exporter" if name == "memcore/onboarding/exporter.py" else "wheel")
                if name in ASSETS and not body.strip():
                    raise SetupError("Empty UI asset")
                if name == f"{DIST}/METADATA":
                    metadata = Parser().parsestr(body, headersonly=True)
    except (BadZipFile, RuntimeError, EOFError, zlib.error):
        raise SetupError("Invalid wheel archive") from None
    if not ASSETS <= members:
        raise SetupError("Missing wheel UI assets")
    if (metadata is None or metadata.get_all("Name") != ["memcore"]
            or metadata.get_all("Version") != [SOURCE_VERSION]):
        raise SetupError("Wrong or missing wheel metadata")
    return dict(wheel_sha256=digest, version=SOURCE_VERSION, specified_rules_zero_hits=True,
                manual_review_required=True)
