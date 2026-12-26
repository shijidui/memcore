"""Stage 3 four-state memory reconciler (NOOP / ADD / SUPERSEDE / CONFLICT_FLAG)."""

from __future__ import annotations

from memcore.timeutil import vault_clock, now_local

import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from memcore.config import VaultPaths, connect_sqlite_ro
from memcore.ingest.extractor import MemoryCandidate, extract_json_object
from memcore.ingest.num_guard import extract_typed_numbers
from memcore.ingest.reconcile_apply import (
    _mark_mem_id_superseded, disk_ids, observation_body, prepare_reconcile_writes,
)
from memcore.ingest.slicer import parse_span_tag
from memcore.ingest.span_codec import fragment_order
from memcore.providers.llm import LLMProvider, LLMProviderError
from memcore.retrieval.client import dot_product, embed_via_daemon_checked, unpack_vec
from memcore.model_identity import ModelMismatch, guard_ingest, index_identity, require_match
from memcore.retrieval.tokenizer import tokenize_for_fts
from memcore.state.migrate import derive_deterministic_mem_id


class ReconcileFailClosedError(RuntimeError):
    """Raised when Stage 3 LLM adjudication fails after retry; carries spent token usage."""

    def __init__(self, message: str, usage: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.usage = usage or {}

RECONCILE_SYSTEM_PROMPT = """你是 MemCore 记忆冲突裁决器（Stage 3）。
对比「新候选记忆」与「库中已有 Top-3 相关活跃记忆」，严格输出 JSON：
{"action": "NOOP | ADD | SUPERSEDE | CONFLICT_FLAG", "old_mem_id": "除 ADD 外填对应旧 mem_id", "reason": "简短裁决依据"}
规则：
- 语义等价复述且值、单位、路径大小写和否定一致 -> NOOP（请标明对应 old_mem_id）
- 仅在有明确证据表明新事实推翻/更新旧状态时（如伤病恢复推翻旧伤、方案改判）-> SUPERSEDE
- 同一稳定画像维度存在矛盾待本人裁决 -> CONFLICT_FLAG
- 独立新信息 -> ADD"""


@dataclass
class ExistingMemory:
    mem_id: str
    doc_path: str
    doc_date: str
    section: str
    title: str
    fact: str
    entity_ids: str
    vec_sim: float = 0.0
    memory_type: str = ""
    evidence: tuple[str, int, int] | None = None
    span_tag: str = ""


@dataclass
class ReconcileDecision:
    action: str  # NOOP | ADD | SUPERSEDE | CONFLICT_FLAG
    candidate: MemoryCandidate
    old_mem_id: str = ""
    reason: str = ""
    new_mem_id: str = ""


def _norm_literal(s: str) -> str:
    return re.sub(r"[\s，。！？、：；,.!?;:\"'`()（）\[\]]+", "", (s or "").lower())


def _literal_similarity(a: str, b: str) -> float:
    na, nb = _norm_literal(a), _norm_literal(b)
    if not na or not nb:
        return 0.0
    return 1.0 if na == nb else SequenceMatcher(None, na, nb, autojunk=False).ratio()


def _load_recent_active_memories(
    index_db: Path,
    days: int = 90,
    entities: frozenset[str] = frozenset(),
    expected=None,
) -> list[tuple[ExistingMemory, Any]]:
    if not index_db.is_file():
        return []
    cutoff = (now_local().date() - timedelta(days=days)).isoformat()
    try:
        conn = connect_sqlite_ro(index_db, timeout=1.0, busy_ms=500)
    except sqlite3.Error as exc:
        raise ReconcileFailClosedError("Cannot open memory index") from exc
    try:
        conn.execute("BEGIN")
        if expected:
            require_match(index_identity(conn), expected)
        rows = conn.execute(
            """
            SELECT mem_id, doc_path, doc_date, section, title, fact, entity_ids, vec, memory_type, source_span
            FROM chunks
            WHERE status = 'active' AND (doc_date >= ?
              OR memory_type IN ('hard_constraint','project_decision') OR entity_ids <> '')
            ORDER BY doc_date DESC
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ReconcileFailClosedError("Cannot read active memories") from exc
    finally:
        conn.close()

    items: list[tuple[ExistingMemory, Any]] = []
    for mid, dpath, ddate, sec, title, fact, eids, blob, kind, span in rows:
        if ddate < cutoff and kind not in ("hard_constraint", "project_decision"):
            if entities.isdisjoint(e.strip() for e in eids.split(",")):
                continue
        mem = ExistingMemory(
            str(mid), str(dpath), str(ddate), str(sec),
            str(title or ""), str(fact or ""), str(eids or ""), memory_type=kind, evidence=parse_span_tag(span), span_tag=span,
        )
        items.append((mem, unpack_vec(blob) if blob is not None else None))
    return items


def find_related_active(
    cand: MemoryCandidate,
    existing: list[tuple[ExistingMemory, Any]],
    cand_vec: list[float] | None = None,
    vec_thresh: float = 0.70,
    top_k: int = 3,
) -> tuple[bool, list[ExistingMemory]]:
    """Return `(is_literal_noop, top_related_memories)`."""
    cand_obj = f"{cand.title} {cand.fact}".strip()
    cand_toks = set(tokenize_for_fts(cand_obj).split())
    cand_ents = set(cand.entity_ids)

    scored: list[tuple[float, ExistingMemory]] = []
    for mem, vec_arr in existing:
        mem_obj = f"{mem.title} {mem.fact}".strip()
        scope = {e.strip() for e in mem.entity_ids.split(",") if e.strip()}
        if scope != cand_ents:
            continue
        # Lossy normalization is only for discovery, never equivalence.
        same_title = cand.title.strip() == mem.title.strip()
        if same_title and cand.fact.strip() == mem.fact.strip() and cand.memory_type == mem.memory_type:
            return True, [mem]
        lit_sim = _literal_similarity(cand_obj, mem_obj)
        sim = dot_product(cand_vec, vec_arr) if (cand_vec is not None and vec_arr is not None) else 0.0
        mem_toks = set(tokenize_for_fts(mem_obj).split())
        union = len(cand_toks | mem_toks)
        jacc = (len(cand_toks & mem_toks) / union) if union > 0 else 0.0
        if same_title or lit_sim >= 0.80 or sim >= vec_thresh or jacc >= (0.25 if scope else 0.35):
            score = (1.0 if same_title else 0.0) + max(sim, jacc, lit_sim)
            scored.append((score, replace(mem, vec_sim=round(sim, 4))))

    scored.sort(key=lambda x: x[0], reverse=True)
    return False, [m for _, m in scored[:top_k]]


@vault_clock
def reconcile_candidates(
    candidates: list[MemoryCandidate],
    paths: VaultPaths,
    judge_provider: LLMProvider,
    use_daemon: bool = False,
    sock_path: Path | None = None,
    candidate_vectors: dict[int, list[float]] | None = None,
    expected_identity=None,
) -> tuple[list[ReconcileDecision], dict[str, Any]]:
    entities = frozenset(e for c in candidates for e in c.entity_ids)
    used = set(disk_ids(paths))
    if candidates and used and not paths.index_db.is_file():
        raise ReconcileFailClosedError("Observation index missing; rebuild before ingest")
    try:
        expected = guard_ingest(paths, use_daemon, sock_path, expected_identity)
        existing = _load_recent_active_memories(paths.index_db, entities=entities, expected=expected)
        used.update(m.mem_id for m, _ in existing)
        vecs_map = dict(candidate_vectors or {})
        if use_daemon and candidates:
            if vecs_map or not expected:
                raise ModelMismatch("Unverified candidate vectors")
            texts = [f"{c.title} {c.fact}".strip() for c in candidates]
            for start in range(0, len(texts), 16):
                vectors, actual = embed_via_daemon_checked(
                    texts[start:start + 16], sock_path or paths.sock_path, timeout=3, expected=expected)
                require_match(expected, actual)
                if not vectors or len(vectors) != len(texts[start:start + 16]):
                    raise ModelMismatch("Incomplete candidate batch")
                vecs_map.update(enumerate(vectors, start))
            dims = {len(v) for v in vecs_map.values()}
            dims.update(len(v) for _, v in existing if v is not None)
            if len(dims) != 1:
                raise ModelMismatch("Inconsistent embedding dimensions")
            guard_ingest(paths, True, sock_path, expected)
    except (ModelMismatch, OSError, sqlite3.Error) as exc:
        raise ReconcileFailClosedError(str(exc)) from exc

    decisions: list[ReconcileDecision] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost_cny": 0.0}

    for idx, cand in enumerate(candidates):
        vec = vecs_map.get(idx)
        exact, related = find_related_active(cand, existing, cand_vec=vec)
        if exact:
            decision = ReconcileDecision("NOOP", cand, reason="exact_equivalence")
        elif not related:
            decision = ReconcileDecision("ADD", cand, reason="no_related_active")
        else:
            decision = _judge(cand, related, judge_provider, usage)
        decisions.append(decision)
        if decision.action not in ("ADD", "SUPERSEDE"):
            continue
        if decision.action == "SUPERSEDE":
            existing = [(m, v) for m, v in existing if m.mem_id != decision.old_mem_id]
        mid = derive_deterministic_mem_id(cand.event_date, observation_body(cand), used)
        decision.new_mem_id = mid
        current = ExistingMemory(mid, "", cand.event_date, cand.section, cand.title, cand.fact,
                                 ",".join(cand.entity_ids), memory_type=cand.memory_type,
                                 evidence=_evidence_range(cand), span_tag=cand.span_tag)
        existing.insert(0, (current, vec))
    return decisions, usage


def _evidence_range(cand):
    return cand.verified_range or parse_span_tag(cand.span_tag)


def _newer(cand, old):
    new_day = date.fromisoformat(cand.event_date)
    old_day = date.fromisoformat(old.doc_date)
    if new_day != old_day:
        return new_day > old_day
    current = fragment_order(cand.span_tag)
    previous = fragment_order(old.span_tag)
    if current and previous and current[:3] == previous[:3]:
        return current[3] >= previous[4]
    new, prior = _evidence_range(cand), old.evidence
    return bool(new and prior and new[0] == prior[0] and new[1] > prior[2])


# Compare explicit values only. The lossy discovery tokenizer folds case and punctuation.
LITERAL = re.compile(
    r"(?:[A-Za-z]:)?[/\\][\w./\\-]+|\.[a-zA-Z][a-zA-Z0-9]*"
    r"|(?<![a-zA-Z])[A-Z]{2,}(?![a-zA-Z])|\d+(?:\.\d+)?"
)
NEGATIVE = re.compile(r"不|没|未|无|别|禁止|禁用|拒绝|取消|放弃|暂停|停止|关闭")


def _value_changed(cand, old):
    a = f"{cand.title} {cand.fact}"
    b = f"{old.title} {old.fact}"
    if len(NEGATIVE.findall(a)) != len(NEGATIVE.findall(b)):
        return True
    if extract_typed_numbers(a) != extract_typed_numbers(b):
        return True
    return set(LITERAL.findall(a)) != set(LITERAL.findall(b))


def _judge(cand, related, judge_provider, usage):
    rel_lines = [
        f"- mem_id={m.mem_id} date={m.doc_date} sim={m.vec_sim:.2f} {m.title} {m.fact}".strip()
        for m in related
    ]
    messages = [
        {"role": "system", "content": RECONCILE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"[新候选记忆] date={cand.event_date} type={cand.memory_type} {cand.title} {cand.fact}\n\n"
                "[库中相关活跃记忆 Top-3]\n" + "\n".join(rel_lines)
            ),
        },
    ]
    parsed: dict[str, Any] | None = None
    action = ""
    old_id = ""
    valid_old_ids = {m.mem_id for m in related}
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = judge_provider.complete(messages, temperature=0.0, response_format={"type": "json_object"})
            usage["prompt_tokens"] += resp.prompt_tokens
            usage["completion_tokens"] += resp.completion_tokens
            usage["cache_hit_tokens"] += resp.cache_hit_tokens
            usage["estimated_cost_cny"] = round(usage["estimated_cost_cny"] + resp.estimated_cost_cny, 6)
            parsed = extract_json_object(resp.content)
            act = str(parsed.get("action") or "").strip().upper()
            if act not in ("NOOP", "ADD", "SUPERSEDE", "CONFLICT_FLAG"):
                raise ValueError(f"Unknown reconcile action: {act!r}")
            cand_old_id = str(parsed.get("old_mem_id") or "").strip()
            if act in ("SUPERSEDE", "CONFLICT_FLAG") and (not cand_old_id or cand_old_id not in valid_old_ids):
                raise ValueError(f"Invalid old_mem_id {cand_old_id!r} for {act}")
            if act == "NOOP" and cand_old_id and cand_old_id not in valid_old_ids:
                raise ValueError(f"Invalid old_mem_id {cand_old_id!r} for NOOP")
            action = act
            old_id = cand_old_id
            last_err = None
            break
        except (LLMProviderError, ValueError, KeyError) as exc:
            last_err = exc
            if attempt == 0:
                from memcore.providers.reservation import maybe_retry_backoff
                maybe_retry_backoff(judge_provider, exc, attempt)
            continue

    if last_err is not None or parsed is None:
        raise ReconcileFailClosedError(
            f"Stage 3 reconcile failed closed after retry: {last_err}",
            usage=dict(usage),
        ) from last_err

    reason = parsed["reason"].strip() if isinstance(parsed.get("reason"), str) else ""
    if action == "NOOP":
        # Older judges omit the ID for NOOP. Check plausible matches, never an unrelated runner-up.
        if old_id:
            matches = [m for m in related if m.mem_id == old_id]
        else:
            same_title = [m for m in related if m.title.strip() == cand.title.strip()]
            matches = same_title or related[:1]
        if matches and all(_value_changed(cand, m) for m in matches):
            return ReconcileDecision("CONFLICT_FLAG", cand, matches[0].mem_id, "关键值或极性变化，需确认")
    if action == "SUPERSEDE":
        old = next(m for m in related if m.mem_id == old_id)
        if not reason or not _newer(cand, old):
            return ReconcileDecision("CONFLICT_FLAG", cand, old_id, "缺少替代依据或无法确认新旧顺序")
    return ReconcileDecision(action, cand, old_id, reason)
