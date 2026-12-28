"""Fail-closed checks shared by the snapshot, wheel and log gates."""
from __future__ import annotations

import hashlib
import io
import re
import stat
import struct
import xml.etree.ElementTree as ET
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
UI_SOURCE_TEXT = {".ts", ".tsx", ".mjs", ".svg"}
DOC_ASSETS = {
    "docs/assets/ui-home-light.png",
    "docs/assets/ui-memories-light.png",
    "docs/assets/ui-memories-dark.png",
    "docs/assets/ui-search-dark.png",
}
DOC_SVGS = {
    "docs/assets/memcore-mark-light.svg",
    "docs/assets/memcore-mark-dark.svg",
    "docs/assets/memcore-wordmark-light.svg",
    "docs/assets/memcore-wordmark-dark.svg",
}
PUBLIC_DOCS = {
    "docs/install.md",
    "docs/clients.md",
    "docs/advanced.md",
    "docs/architecture.md",
    "docs/zh/install.md",
    "docs/zh/clients.md",
    "docs/zh/advanced.md",
    "docs/zh/architecture.md",
}
_MAX_SVG_BYTES = 64 * 1024
_SVG_NS = "http://www.w3.org/2000/svg"
_UNSAFE_SVG_TAGS = {"script", "foreignobject", "iframe", "object", "embed", "image", "audio", "video", "use"}
ASSETS = {"memcore/ui/static/" + name for name in ("index.html", "styles.css", "app.js")}
DIST = f"memcore-{SOURCE_VERSION}.dist-info"

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_SAFE_PNG_CHUNKS = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND", b"sRGB", b"gAMA", b"pHYs"}
_MAX_PNG_BYTES = 2 * 1024 * 1024
_MAX_PNG_DIM = 2560
_MAX_PNG_RAW = 32 * 1024 * 1024
_MAX_WHEEL_BYTES = 10 * 1024 * 1024
_MAX_MEMBER_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_UNCOMPRESSED = 20 * 1024 * 1024
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_PNG_DEPTHS = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}


def validate_name(name, *, wheel=False):
    parts = name.split("/")
    if (any(c in name for c in "\\:") or any(ord(c) < 32 for c in name)
            or any(not p or p.endswith((" ", ".")) or p.lower() == ".git" or p.lower().startswith(".env")
                   for p in parts)):
        raise SetupError("Unsafe file path")
    if wheel and name in {f"{DIST}/{n}" for n in ("METADATA", "WHEEL", "RECORD")}:
        return
    if not wheel and (name in DOC_ASSETS or name in DOC_SVGS):
        return
    path = PurePosixPath(name)
    if not wheel and name.startswith("ui/") and path.suffix in UI_SOURCE_TEXT:
        return
    if path.name not in {"LICENSE", ".gitignore"} and path.suffix not in TEXT:
        raise SetupError("Unexpected file type")


def validate_png(data: bytes) -> None:
    """Pure stdlib strict PNG structural, chunk-allowlist, CRC32, and scanline validator."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33 or len(data) > _MAX_PNG_BYTES:
        raise SetupError("Invalid PNG size")
    if data[:8] != _PNG_SIG:
        raise SetupError("Invalid PNG signature")
    pos = 8
    idat_parts: list[bytes] = []
    seen_ancillary: set[bytes] = set()
    width = height = bit_depth = color_type = 0
    seen_ihdr = seen_iend = False
    while pos < len(data):
        if pos + 12 > len(data):
            raise SetupError("Truncated PNG chunk")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = bytes(data[pos + 4 : pos + 8])
        end = pos + 8 + length
        if end + 4 > len(data):
            raise SetupError("Truncated PNG payload")
        payload = bytes(data[pos + 8 : end])
        crc = struct.unpack(">I", data[end : end + 4])[0]
        if (zlib.crc32(ctype + payload) & 0xFFFFFFFF) != crc:
            raise SetupError("PNG CRC32 mismatch")
        pos = end + 4
        if ctype not in _SAFE_PNG_CHUNKS:
            raise SetupError("Disallowed PNG chunk")
        if not seen_ihdr:
            if ctype != b"IHDR" or length != 13:
                raise SetupError("Missing or malformed PNG IHDR")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if (not 1 <= width <= _MAX_PNG_DIM or not 1 <= height <= _MAX_PNG_DIM
                    or color_type not in _PNG_CHANNELS or bit_depth not in _PNG_DEPTHS[color_type]
                    or comp != 0 or filt != 0 or interlace != 0):
                raise SetupError("Unsupported or unsafe PNG IHDR")
            seen_ihdr = True
        elif ctype == b"IHDR":
            raise SetupError("Duplicate PNG IHDR")
        elif ctype == b"IDAT":
            idat_parts.append(payload)
        elif ctype == b"IEND":
            if length != 0:
                raise SetupError("Malformed PNG IEND")
            seen_iend = True
            if pos != len(data):
                raise SetupError("Trailing data after PNG IEND")
            break
        else:
            if ctype in seen_ancillary:
                raise SetupError("Duplicate PNG ancillary chunk")
            seen_ancillary.add(ctype)
            if ctype == b"gAMA" and length != 4:
                raise SetupError("Malformed PNG gAMA chunk")
            if ctype == b"sRGB" and (length != 1 or payload[0] > 3):
                raise SetupError("Malformed PNG sRGB chunk")
            if ctype == b"pHYs" and (length != 9 or payload[8] > 1):
                raise SetupError("Malformed PNG pHYs chunk")
            if ctype == b"PLTE" and (length == 0 or length > 768 or length % 3 != 0):
                raise SetupError("Malformed PNG PLTE chunk")
            if ctype == b"tRNS" and not (1 <= length <= 256):
                raise SetupError("Malformed PNG tRNS chunk")
    if not (seen_ihdr and seen_iend and idat_parts):
        raise SetupError("Incomplete PNG image")

    stride = (width * _PNG_CHANNELS[color_type] * bit_depth + 7) // 8
    expected = height * (1 + stride)
    if expected <= 0 or expected > _MAX_PNG_RAW:
        raise SetupError("PNG decoded size exceeds limit")
    try:
        dec = zlib.decompressobj()
        raw = dec.decompress(b"".join(idat_parts), expected + 1)
        if len(raw) > expected or dec.unconsumed_tail:
            raise SetupError("PNG decompressed size exceeds limit")
        tail = dec.flush(1)
    except zlib.error:
        raise SetupError("Corrupt PNG IDAT stream") from None
    if not dec.eof or dec.unused_data or dec.unconsumed_tail or tail or len(raw) != expected:
        raise SetupError("PNG decompressed length mismatch")
    row_step = 1 + stride
    for y in range(height):
        if raw[y * row_step] > 4:
            raise SetupError("Invalid PNG scanline filter")


def validate_svg(text: str) -> None:
    """Strict self-contained SVG sanitizer for public README emblems."""
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > _MAX_SVG_BYTES:
        raise SetupError("Invalid SVG size")
    stripped = text.strip()
    if re.search(r"<!(?:DOCTYPE|ENTITY)|<\?xml-stylesheet", stripped, re.I):
        raise SetupError("Disallowed SVG prolog or entity")
    try:
        root = ET.fromstring(stripped)
    except ET.ParseError:
        raise SetupError("Malformed SVG XML") from None
    if root.tag not in ("svg", f"{{{_SVG_NS}}}svg"):
        raise SetupError("Unexpected SVG root tag")
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag in _UNSAFE_SVG_TAGS:
            raise SetupError(f"Disallowed SVG element: {tag}")
        for attr, val in elem.attrib.items():
            aname = attr.rsplit("}", 1)[-1].lower()
            if aname.startswith("on") or aname == "href":
                raise SetupError(f"Disallowed SVG attribute: {aname}")
            if re.search(r"javascript:|data:|https?://", val, re.I) and val.strip() != _SVG_NS:
                raise SetupError("Disallowed SVG URI reference")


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
    wpath = Path(wheel_path)
    if wpath.stat().st_size > _MAX_WHEEL_BYTES:
        raise SetupError("Wheel exceeds size limit")
    data = wpath.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise SetupError("Wheel SHA256 mismatch")
    members = set()
    metadata = None
    total_uncompressed = 0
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
                if item.file_size < 0 or item.file_size > _MAX_MEMBER_BYTES:
                    raise SetupError("Wheel member exceeds size limit")
                total_uncompressed += item.file_size
                if total_uncompressed > _MAX_TOTAL_UNCOMPRESSED:
                    raise SetupError("Wheel uncompressed size exceeds limit")
                members.add(name)
                scanner.check(decode(item.comment), "wheel")
                raw = archive.read(item)
                if len(raw) > _MAX_MEMBER_BYTES:
                    raise SetupError("Wheel member actual size exceeds limit")
                body = decode(raw)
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
