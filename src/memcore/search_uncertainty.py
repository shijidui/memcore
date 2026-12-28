"""Pure warnings for verified explicit search candidates across all transports."""

from __future__ import annotations

from collections.abc import Sequence
import re

from memcore.retrieval.bm25_fallback import informative_query_tokens
from memcore.retrieval.tokenizer import tokenize_for_fts

_ASCII_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z][A-Za-z0-9]*(?:[-._][A-Za-z0-9]+)*|[0-9]+(?:[-._][A-Za-z0-9]+)+)(?![A-Za-z0-9])")
_CJK_CODE_RE = re.compile(r"(?<!\d)\d+(?:站|号|期|楼|层|线|组|班|批次)")


def _extract_explicit_identifiers(query: str) -> tuple[list[str], list[str]]:
    ascii_codes = list(dict.fromkeys(
        m.group(0) for m in _ASCII_CODE_RE.finditer(query or "")
        if any(c.isdigit() for c in m.group(0)) and (any(c.isalpha() for c in m.group(0)) or "." in m.group(0) or "-" in m.group(0))
    ))
    cjk_codes = list(dict.fromkeys(m.group(0) for m in _CJK_CODE_RE.finditer(query or "")))
    return ascii_codes, cjk_codes


def _matches_identifier(code: str, text: str, *, cjk: bool) -> bool:
    if cjk:
        return bool(re.search(rf"(?<!\d){re.escape(code)}", text))
    left = r"(?<![A-Za-z0-9])(?<![A-Za-z0-9][._-])"
    right = r"(?![A-Za-z0-9])(?!\.[0-9A-Za-z])(?![-_][0-9A-Za-z])"
    if re.search(rf"{left}{re.escape(code)}{right}", text, re.I):
        return True
    if "-" in code or "_" in code:
        parts = [re.escape(p) for p in re.split(r"[-_]+", code) if p]
        if len(parts) >= 2:
            flex = r"[-_\s]+".join(parts)
            return bool(re.search(rf"{left}{flex}{right}", text, re.I))
    return False


def assess_search_uncertainty(
    query: str,
    hits: Sequence[dict],
    *,
    query_tokens: Sequence[str] | None = None,
    query_entities: Sequence[str] = (),
) -> tuple[bool, str]:
    """No warning means only that neither heuristic fired, never confirmation."""
    if not hits:
        return False, ""
    ascii_codes, cjk_codes = _extract_explicit_identifiers(query)
    if ascii_codes or cjk_codes:
        for hit in hits:
            text = f"{hit.get('title', '')} {hit.get('fact', '')}"
            if (all(_matches_identifier(c, text, cjk=False) for c in ascii_codes)
                    and all(_matches_identifier(c, text, cjk=True) for c in cjk_codes)):
                break
        else:
            return True, "unmatched_identifier"

    top = hits[0]
    if not query_entities and float(top.get("bm25_norm", 0.0)) < 0.25 and float(top.get("vec_sim", 0.0)) < 0.56:
        tokens = informative_query_tokens(query, query_tokens)
        if tokens:
            text = f"{top.get('title', '')} {top.get('fact', '')}"
            if len(tokens.intersection(tokenize_for_fts(text).split())) / len(tokens) < 0.50:
                return True, "weak_grounding"
    return False, ""
