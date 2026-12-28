"""Lightweight query cleaning, worker detection and personal intent signals."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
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


_EN_PERSONAL = re.compile(
    r"\b(?:my|mine|myself|i\s+(?:prefer|decided|chose|used|bought|agreed|mentioned|plan|always|usually))\b",
    re.I,
)
_EN_REQUEST = re.compile(r"\b(?:(?:help|tell|show|give|teach)\s+me|how\s+(?:do|can|should)\s+i)\b", re.I)
_EN_ERROR = re.compile(
    r"\bi\s+(?:get|got|see|hit)\s+(?:an?\s+)?(?:[\w.-]+\s+){0,6}\w*(?:error|exception|traceback|bug)\b",
    re.I,
)


def _english_personal(text):
    lower = text.lower()
    if any(pat in lower for pat in HARD_STACK_PATTERNS) or len(STACK_LINE_RE.findall(text)) >= 3:
        return False
    for clause in re.split(r"[,，。！？!?;；\n]|\.\s+|\b(?:but|and)\b", FENCED_CODE_RE.sub(" ", text), flags=re.I):
        if _EN_REQUEST.search(clause) or _EN_ERROR.search(clause):
            continue
        if _EN_PERSONAL.search(clause) and not any(tok in clause.lower() for tok in EN_ERROR_TOKENS):
            return True
    return False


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
    return bool(FIRST_PERSON_PRONOUN_RE.search(stripped)) or _english_personal(cleaned)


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
        if not has_cjk and (_EN_ERROR.search(q) or any(tok in q_lower for tok in EN_ERROR_TOKENS)):
            return "code_noise"

    return ""
