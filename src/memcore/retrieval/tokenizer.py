"""Query cleaning, tech-term-preserving FTS5 tokenization, head-tail token selection & skip rules.

Pure Python stdlib (zero numpy/onnxruntime/tokenizers).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
TECH_TERM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z][A-Za-z0-9]*\+\+[0-9]*|[A-Za-z]#|[A-Za-z0-9]+(?:[\-._][A-Za-z0-9]+)+|[A-Za-z0-9]{2,})(?![A-Za-z0-9_])"
)
FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
INACTIVE_RE = re.compile(
    r"(?:<!--\s*(?:superseded|retracted|expired)\b|\bstatus=(?:superseded|retracted|expired)\b|\bsuperseded\s+by=)",
    re.I,
)
PROVENANCE_COMMENT_RE = re.compile(r"\s*<!--\s*src:([\s\S]*?)-->\s*", re.I)
MEM_COMMENT_RE = re.compile(r"\s*<!--\s*mem:([\s\S]*?)-->\s*", re.I)
STATUS_COMMENT_RE = re.compile(r"\s*<!--\s*(superseded|retracted|expired)\s*:([\s\S]*?)-->\s*", re.I)

META_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|system-reminder|memory_system|personal_memory_context|recalled_personal_memories)>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|system-reminder|memory_system|personal_memory_context|recalled_personal_memories)>"
)
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")

TRIVIAL_ACKS: set[str] = {
    "1", "2", "3", "ok", "yes", "no", "y", "n",
    "行", "好", "好的", "可以", "继续", "嗯", "哦", "谢谢", "收到", "明白了", "重启了",
}

SHELL_PREFIXES: tuple[str, ...] = (
    "git ", "python", "pip", "npm ", "pnpm ", "yarn ", "curl ", "ls ", "cd ",
    "mkdir ", "rm ", "cp ", "mv ", "docker ", "ssh ", "cat ", "grep ", "rg ",
    "pytest", "cargo ", "make ",
)

HARD_STACK_PATTERNS: tuple[str, ...] = (
    "traceback (most recent call last)",
    "diff --git ",
    "segmentation fault",
    "addresssanitizer:",
    "undefinedbehaviorsanitizer:",
    "panic: ",
    "error[e0",
)

EN_ERROR_TOKENS: tuple[str, ...] = (
    "syntaxerror", "typeerror", "referenceerror", "nullpointerexception",
    "keyerror", "valueerror", "indexerror", "attributeerror", "segfault",
    "http 500", "error 404", "exit code", "errno ",
)

STACK_LINE_RE = re.compile(
    r"^\s*(?:at\s+\S+\s*\(|File\s+\".+\",\s+line\s+\d+|@@\s+-\d+|\d+\s*\|\s+|E\s{2,}\w+Error:)",
    re.MULTILINE,
)

FTS_STOP_CHARS: set[str] = set("的了么呢吗吧啊呀着过")

# Unambiguous subject-less personal state / butler commands (zero generic nouns).
PERSONAL_HINT_WORDS: tuple[str, ...] = (
    "好累", "脑子转不动", "转不动", "有点焦虑", "好焦虑", "睡不着", "失眠", "烦死了", "压力好大", "崩溃了",
    "核对画像", "待办ddl", "待办事项", "本月支出", "花了多少", "最近状态", "周度复盘", "帮我复盘", "老规矩", "按之前定的",
)

LEXICAL_NON_PRONOUN_ME_RE = re.compile(r"(?:自我|忘我|大我|小我|无我|我方|敌我)")
# Assistant-directed polite/negated benefactives ("帮我写...", "别帮我删文件", "给我解释...") except autonomy boundaries ("替我拍板/做决定").
POLITE_BENEFACTIVE_RE = re.compile(
    r"(?:不|别|莫|没|不用|不要|先别|千万别)?(?:请.{0,2}|麻烦|劳驾)?"
    r"(?:(?:帮|给|教|带|为|告诉|让)(?:我|咱们)(?!的)|替(?:我|咱们)(?!(?:的|拍板|做主|做决定|拿主意|定夺)))"
)
# Rhetorical learner how-to / textbook proof questions ("我平时怎么理解虚拟内存...", "...怎么证明") are generic knowledge asks.
PEDAGOGICAL_ME_CLAUSE_RE = re.compile(
    r"(?:我|咱们)(?:平时|一般|通常)?(?:应该|该|要|想|可以)?(?:怎么|如何)(?:理解|证明|推导|求解|计算|入门|学习|掌握)"
)
PEDAGOGICAL_PROOF_TAIL_RE = re.compile(r"(?:怎么|如何)(?:证明|推导|求解|求导|化简)[？?]?$")
# Pro-drop Chinese personal frames: deictic schedule, personal deadline/exam date, and short perfective task completion ("...了吗/了没").
PRODROP_PERSONAL_RE = re.compile(
    r"(?:"
    r"(?:今天|明天|后天|今晚|明早|周末|这周|本周|下周|下个月|寒假|暑假|放假后)[^\s，。！？,!?]{0,6}"
    r"(?:有什么|有啥|有哪些|有空|怎么安排|干嘛|干什么|上什么课|有什么课|有课吗|几点)|"
    r"(?:几号|哪天|哪一天|什么时候|啥时候|几点)[^\s，。！？,!?]{0,4}(?:考|考试|交|截止|到期|续费|答辩|组会|放假|开学)|"
    r"(?:[^\s，。！？,!?]{1,10})(?:几号|哪天)(?:考|交|截止|到期|续费|答辩|放假|开学)|"
    r"^(?!.*(?:这样|这么|这段|这个写法|上面|你|您))[^\n`]{2,20}(?:了吗|了没|了么|完没|好了吗)[？?]?$"
    r")"
)
FIRST_PERSON_PRONOUN_RE = re.compile(r"(?:咱们|本人|我自己|我|(?<![^\s，。！？,!?])咱)")

ANAPHORA_RE = re.compile(
    r"(?:这(?:个|些|俩|两|种|条|事)|那(?:个|些|俩|两|种|条|事)|老规矩|照旧|按之前|上面|刚才|第[一二三123]个|选哪个|怎么选|还是纠结|你怎么看)"
)

WORKER_PROMPT_RE = re.compile(
    r"(?:(?:\bTask\s*ID\b[\s\S]{0,200}\bDispatch\s*ID\b)|(?:\borca\s+orchestration\s+worker_done\b)|(?:\bworker_done\b[\s\S]{0,160}\bDispatch\b))",
    re.I,
)

INTERNAL_PROMPT_PREFIXES: tuple[str, ...] = (
    "【记忆中枢",
    "你是用户的记忆管家",
    "你是用户的长期记忆管家",
    "你是个人记忆底座的后台提炼引擎",
    "你是个人记忆底座的周期性睡眠整理引擎",
)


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


def extract_clean_query(raw: str) -> str:
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    return META_BLOCK_RE.sub("", text).strip()


def is_worker_or_subagent(
    raw_text: str = "",
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
) -> bool:
    """Detect background workers / subagents without false-skipping main `--agent` sessions."""
    e = env if env is not None else os.environ
    if e.get("PERSONAL_MEMORY_SKIP") == "1" or e.get("CLAUDE_JOB_DIR"):
        return True
    if isinstance(hook_payload, dict):
        if bool(hook_payload.get("isSidechain")) or bool(hook_payload.get("agent_id")):
            return True
    clean = extract_clean_query(raw_text)
    if not clean:
        return False
    if clean.lstrip().startswith(INTERNAL_PROMPT_PREFIXES):
        return True
    return bool(WORKER_PROMPT_RE.search(clean))


def has_personal_signal(text: str) -> bool:
    """First-principles Signal P: first-person self-reference (minus benefactives/pedagogical how-to) or pro-drop personal frames."""
    if not text:
        return False
    cleaned = text.strip()
    lowered = cleaned.lower()
    if any(w in lowered for w in PERSONAL_HINT_WORDS):
        return True
    if PRODROP_PERSONAL_RE.search(cleaned):
        return True
    if PEDAGOGICAL_PROOF_TAIL_RE.search(cleaned):
        return False
    stripped = LEXICAL_NON_PRONOUN_ME_RE.sub(" ", cleaned)
    stripped = POLITE_BENEFACTIVE_RE.sub(" ", stripped)
    stripped = PEDAGOGICAL_ME_CLAUSE_RE.sub(" ", stripped)
    return bool(FIRST_PERSON_PRONOUN_RE.search(stripped))


def skip_query_reason(
    raw_query: str,
    env: Mapping[str, str] | None = None,
    hook_payload: dict[str, Any] | None = None,
) -> str:
    q = extract_clean_query(raw_query)
    if not q:
        return "empty"
    if is_worker_or_subagent(q, env=env, hook_payload=hook_payload):
        return "worker"

    normalized = re.sub(r"[\s。，！？!?,.\n]+", "", q).lower()
    if normalized in TRIVIAL_ACKS:
        return "trivial_ack"

    q_lower = q.lower().lstrip()
    has_personal = has_personal_signal(q)
    nonws = re.sub(r"\s+", "", q)
    if len(nonws) < (3 if has_personal else 6):
        return "short"

    has_cjk = bool(CJK_RUN_RE.search(q))
    if any(q_lower.startswith(p) for p in SHELL_PREFIXES) and not has_cjk and "\n" not in q.strip():
        return "shell"

    code_chars = sum(len(m.group(0)) for m in FENCED_CODE_RE.finditer(q))
    if code_chars > 0 and (code_chars / max(len(q), 1)) > 0.45 and not has_personal:
        return "code_ratio"

    if not has_personal:
        if any(pat in q_lower for pat in HARD_STACK_PATTERNS):
            return "code_noise"
        if len(STACK_LINE_RE.findall(q)) >= 3:
            return "code_noise"
        if not has_cjk and any(tok in q_lower for tok in EN_ERROR_TOKENS):
            return "code_noise"

    return ""


def build_contextual_query(clean_q: str, topic_anchor: str) -> str:
    """Append session topic anchor when current query is short and contains anaphora."""
    anchor = (topic_anchor or "").strip()
    if not anchor or anchor == clean_q or anchor in clean_q:
        return clean_q
    if len(re.sub(r"\s+", "", clean_q)) <= 32 and ANAPHORA_RE.search(clean_q):
        return f"{clean_q} {anchor}"
    return clean_q
