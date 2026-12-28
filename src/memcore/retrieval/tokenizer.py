"""Query cleaning, tech-term-preserving FTS5 tokenization, head-tail token selection & skip rules.

Pure Python stdlib (zero numpy/onnxruntime/tokenizers).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Preserve the tokenizer import surface for existing callers.
from memcore.retrieval.signals import (
    CJK_RUN_RE, FENCED_CODE_RE, META_BLOCK_RE,
    USER_REQ_RE, TRIVIAL_ACKS, SHELL_PREFIXES,
    HARD_STACK_PATTERNS, EN_ERROR_TOKENS, STACK_LINE_RE,
    PERSONAL_HINT_WORDS, LEXICAL_NON_PRONOUN_ME_RE, POLITE_BENEFACTIVE_RE,
    PEDAGOGICAL_ME_CLAUSE_RE, PEDAGOGICAL_PROOF_TAIL_RE, PRODROP_PERSONAL_RE,
    FIRST_PERSON_PRONOUN_RE, ANAPHORA_RE, WORKER_PROMPT_RE,
    INTERNAL_PROMPT_PREFIXES, extract_clean_query, is_worker_or_subagent,
    has_personal_signal, skip_query_reason,
)

ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
TECH_TERM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z][A-Za-z0-9]*\+\+[0-9]*|[A-Za-z]#|[A-Za-z0-9]+(?:[\-._][A-Za-z0-9]+)+|[A-Za-z0-9]{2,})(?![A-Za-z0-9_])"
)
INACTIVE_RE = re.compile(
    r"(?:<!--\s*(?:superseded|retracted|expired)\b|\bstatus=(?:superseded|retracted|expired)\b|\bsuperseded\s+by=)",
    re.I,
)
PROVENANCE_COMMENT_RE = re.compile(r"\s*<!--\s*src:([\s\S]*?)-->\s*", re.I)
MEM_COMMENT_RE = re.compile(r"\s*<!--\s*mem:([\s\S]*?)-->\s*", re.I)
STATUS_COMMENT_RE = re.compile(r"\s*<!--\s*(superseded|retracted|expired)\s*:([\s\S]*?)-->\s*", re.I)

FTS_STOP_CHARS: set[str] = set("的了么呢吗吧啊呀着过")

def strip_provenance_comments(text: str) -> tuple[str, str]:
    """Strip <!-- src: ... --> and <!-- mem: ... --> comments; return (clean_text, merged_sources)."""
    sources: list[str] = []
    for m in PROVENANCE_COMMENT_RE.finditer(text):
        for part in m.group(1).split(","):
            s = part.strip()
            if s and s not in sources:
                sources.append(s)
    for m in MEM_COMMENT_RE.finditer(text):
        m_src = re.search(r"\bsrc=([^\s]+)", m.group(1))
        if m_src:
            for part in m_src.group(1).split(","):
                s = part.strip()
                if s and s not in sources:
                    sources.append(s)
    cleaned = PROVENANCE_COMMENT_RE.sub(" ", text)
    cleaned = MEM_COMMENT_RE.sub(" ", cleaned)
    cleaned = STATUS_COMMENT_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, ",".join(sources)


def _encode_tech_token_for_fts(raw_term: str) -> list[str]:
    """Encode technical terms (`C++20`, `RISC-V`, `tile_kernel`, `index.rev`) into FTS5-safe atomic tokens."""
    low = raw_term.lower()
    out: list[str] = []
    if "++" in low:
        fused = low.replace("++", "pp")
        fused = re.sub(r"[^a-z0-9]+", "", fused)
        if fused:
            out.append(fused)
        if low.startswith("c++") and "cpp" not in out:
            out.append("cpp")
    elif "#" in low:
        fused = re.sub(r"[^a-z0-9]+", "", low.replace("#", "sharp"))
        if fused:
            out.append(fused)
    elif any(ch in low for ch in ("-", ".", "_")):
        fused = re.sub(r"[^a-z0-9]+", "", low)
        if len(fused) >= 2:
            out.append(fused)
        for part in re.split(r"[\-._]+", low):
            if len(part) >= 2:
                out.append(part)
    elif len(low) >= 2:
        out.append(low)
    return out


def extract_tech_tokens(text: str) -> list[str]:
    """Extract preserved technical terms in canonical lowercase (e.g. `c++20`, `risc-v`, `tile_kernel`)."""
    seen: list[str] = []
    for m in TECH_TERM_RE.finditer(text or ""):
        tok = m.group(0).lower()
        if tok not in seen:
            seen.append(tok)
    return seen


def tokenize_for_fts(text: str) -> str:
    """Emit FTS5 `unicode61`-safe tokens preserving tech terms (`C++20`->`cpp20`, `RISC-V`->`riscv`) + CJK bigrams."""
    tokens: list[str] = []
    for m in TECH_TERM_RE.finditer(text or ""):
        tokens.extend(_encode_tech_token_for_fts(m.group(0)))
    for m in CJK_RUN_RE.finditer(text or ""):
        run = m.group(0)
        if len(run) == 1:
            if run not in FTS_STOP_CHARS:
                tokens.append(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg[0] in FTS_STOP_CHARS or bg[1] in FTS_STOP_CHARS:
                    continue
                tokens.append(bg)
    return " ".join(tokens)


def select_query_tokens(
    text: str,
    max_tokens: int = 32,
    priority_terms: Sequence[str] = (),
) -> list[str]:
    """Select up to `max_tokens` high-information FTS tokens with tech/entity priority + head-tail balance.

    Abolishes naive `[:24]` prefix truncation so core keywords at the tail of an 80-char query survive.
    """
    priority_set: set[str] = set()
    for pt in priority_terms:
        priority_set.update(tokenize_for_fts(pt).split())

    tech_ordered: list[str] = []
    for m in TECH_TERM_RE.finditer(text or ""):
        for enc in _encode_tech_token_for_fts(m.group(0)):
            if enc not in tech_ordered:
                tech_ordered.append(enc)

    cjk_ordered: list[str] = []
    for m in CJK_RUN_RE.finditer(text or ""):
        run = m.group(0)
        if len(run) == 1:
            if run not in FTS_STOP_CHARS and run not in cjk_ordered:
                cjk_ordered.append(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg[0] in FTS_STOP_CHARS or bg[1] in FTS_STOP_CHARS:
                    continue
                if bg not in cjk_ordered:
                    cjk_ordered.append(bg)

    # Tier 1: entity-priority CJK tokens & bounded tech terms (paths must not starve Chinese keywords)
    selected: list[str] = []
    remaining_cjk: list[str] = []
    for tok in cjk_ordered:
        if tok in priority_set and tok not in selected:
            selected.append(tok)
        elif tok not in selected:
            remaining_cjk.append(tok)
    tech_cap = max(max_tokens // 2, max_tokens - len(selected) - len(remaining_cjk))
    for tok in tech_ordered[:tech_cap]:
        if tok not in selected:
            selected.append(tok)

    if len(selected) >= max_tokens:
        return selected[:max_tokens]

    budget = max_tokens - len(selected)
    if len(remaining_cjk) <= budget:
        selected.extend(remaining_cjk)
        return selected

    # Head-tail balanced sampling to protect both opening topic and closing core ask
    head_n = budget // 2
    tail_n = budget - head_n
    chosen_cjk = remaining_cjk[:head_n] + (remaining_cjk[-tail_n:] if tail_n > 0 else [])
    for tok in chosen_cjk:
        if tok not in selected:
            selected.append(tok)
    return selected[:max_tokens]


def build_contextual_query(clean_q: str, topic_anchor: str) -> str:
    """Append session topic anchor when current query is short and contains anaphora."""
    anchor = (topic_anchor or "").strip()
    if not anchor or anchor == clean_q or anchor in clean_q:
        return clean_q
    if len(re.sub(r"\s+", "", clean_q)) <= 32 and ANAPHORA_RE.search(clean_q):
        return f"{clean_q} {anchor}"
    return clean_q
