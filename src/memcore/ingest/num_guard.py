"""Deterministic Chinese numeral normalization, typed number extraction & polarity guard."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta

ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
CN_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})[日号]")
MD_DATE_RE = re.compile(r"(?<!\d)(\d{2})-(\d{2})(?!\d)")

PCT_NUM_RE = re.compile(r"(?:百分之\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*%)")
MONEY_NUM_RE = re.compile(
    r"(?:(?:¥|\$|￥)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:元|块|人民币|美元|rmb|cny|usd)(?![a-z]))",
    re.IGNORECASE,
)
UNIT_NUM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*"
    r"(毫秒|微秒|秒|分钟|小时|摄氏度|度|℃|°c|倍|公里|千米|厘米|毫米|米|公斤|千克|克|字节|"
    r"bytes|byte|ms|us|sec|s|min|hr|kb|mb|gb|tb|mhz|ghz|hz|km|cm|mm|kg|万|亿)(?![a-z])",
    re.IGNORECASE,
)
UNIT_CANON_MAP: dict[str, str] = {
    "毫秒": "ms", "微秒": "us", "秒": "sec", "s": "sec",
    "分钟": "min", "小时": "hr",
    "度": "deg", "摄氏度": "deg", "℃": "deg", "°c": "deg",
    "倍": "times", "字节": "byte", "bytes": "byte", "byte": "byte",
    "公里": "km", "千米": "km", "厘米": "cm", "毫米": "mm", "米": "m",
    "公斤": "kg", "千克": "kg", "克": "g",
}
PLAIN_HIGH_RISK_NUM_RE = re.compile(r"\b\d+\.\d+\b|\b\d{2,}\b")

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
CN_NUM_RE = re.compile(r"(?:[一二两三四五六七八九]?百(?!分之)|[一二两三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])")

POLARITY_RE = re.compile(r"取消|放弃|暂停|停止|恢复|关闭|开启|禁用|启用|拒绝|同意|[不没未非无别]")


def _cn_token_to_arabic(token: str) -> str:
    if token in CN_DIGITS:
        return str(CN_DIGITS[token])
    if token.endswith("百"):
        hundreds = CN_DIGITS.get(token[:-1], 1) if token[:-1] else 1
        return str(hundreds * 100)
    if "十" in token:
        parts = token.split("十", 1)
        tens = CN_DIGITS.get(parts[0], 1) if parts[0] else 1
        ones = CN_DIGITS.get(parts[1], 0) if parts[1] else 0
        return str(tens * 10 + ones)
    return token


def normalize_chinese_numerals(text: str) -> str:
    """Normalize Chinese numerals (一..九十九/两) to Arabic digits for fair number comparison."""
    return CN_NUM_RE.sub(lambda m: _cn_token_to_arabic(m.group(0)), text or "")


def strip_exempt_relative_dates(text: str, start_d: date, end_d: date, pad_days: int = 7) -> str:
    """Remove date expressions falling within `[start_d - pad_days, end_d + pad_days]`."""
    lo = start_d - timedelta(days=pad_days)
    hi = end_d + timedelta(days=pad_days)

    def _iso_sub(m: re.Match[str]) -> str:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return " " if lo <= d <= hi else m.group(0)
        except ValueError:
            return m.group(0)

    def _md_sub(m: re.Match[str]) -> str:
        mo, dy = int(m.group(1)), int(m.group(2))
        for yr in {lo.year, hi.year}:
            try:
                d = date(yr, mo, dy)
                if lo <= d <= hi:
                    return " "
            except ValueError:
                pass
        return m.group(0)

    out = ISO_DATE_RE.sub(_iso_sub, text)
    out = CN_DATE_RE.sub(_md_sub, out)
    out = MD_DATE_RE.sub(_md_sub, out)
    return out


def extract_typed_numbers(text: str, include_plain: bool = True) -> set[tuple[str, str]]:
    """Extract high-risk numbers carrying strict unit categories (`pct`, `money`, `unit:*`, `num`)."""
    norm = normalize_chinese_numerals(text)
    typed: set[tuple[str, str]] = set()
    claimed_spans: list[tuple[int, int]] = []
    for m in PCT_NUM_RE.finditer(norm):
        val = m.group(1) or m.group(2)
        if val:
            typed.add(("pct", val))
            claimed_spans.append(m.span())
    for m in MONEY_NUM_RE.finditer(norm):
        val = m.group(1) or m.group(2)
        if val:
            typed.add(("money", val))
            claimed_spans.append(m.span())
    for m in UNIT_NUM_RE.finditer(norm):
        raw_u = m.group(2).lower()
        canon_u = UNIT_CANON_MAP.get(raw_u, raw_u)
        typed.add((f"unit:{canon_u}", m.group(1)))
        claimed_spans.append(m.span())
    if include_plain:
        for m in PLAIN_HIGH_RISK_NUM_RE.finditer(norm):
            s0, s1 = m.span()
            if not any(cs <= s0 and s1 <= ce for cs, ce in claimed_spans):
                typed.add(("num", m.group(0)))
    return typed


def has_polarity_or_number_mismatch(a: str, b: str) -> bool:
    """Return True if two strings differ in negation/state polarity markers or numeric values."""
    if Counter(POLARITY_RE.findall(a or "")) != Counter(POLARITY_RE.findall(b or "")):
        return True
    na = Counter(re.findall(r"\d+(?:\.\d+)?", normalize_chinese_numerals(a or "")))
    nb = Counter(re.findall(r"\d+(?:\.\d+)?", normalize_chinese_numerals(b or "")))
    return na != nb
