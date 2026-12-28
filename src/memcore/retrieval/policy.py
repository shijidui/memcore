"""Orthogonal two-signal 2D Policy Pre-Filter and type-differentiated time decay (V4 §2.4).

Pure Python stdlib (zero heavy ML imports). Runs in <0.05ms BEFORE Cross-Encoder reranking
so generic technical queries short-circuit with 0 reranker calls.
"""

from __future__ import annotations

from memcore.timeutil import now_local

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from memcore.retrieval.tokenizer import has_personal_signal
from memcore.state.entities import EntityRegistry

EMOTION_EXPLICIT_RE = re.compile(
    r"(?:好累|脑子转不动|转不动|有点焦虑|好焦虑|好疲惫|好烦|崩溃了|压力好大|压力很大|失眠|睡不着|没精神|不想动|烦死了|心情不好)"
)

TYPE_HALF_LIFE_DAYS: dict[str, float] = {
    "hard_constraint": 0.0,  # decay = 1.0 (never decays)
    "project_decision": 60.0,
    "fact": 60.0,
    "milestone": 60.0,
    "personal_pattern": 30.0,
    "emotional_pulse": 14.0,
    "legacy_untyped": 45.0,
}


@dataclass(frozen=True)
class PolicyContext:
    has_personal_or_decision: bool
    has_emotion_signal: bool
    query_entities: tuple[str, ...]
    cwd_entities: tuple[str, ...]
    sliding_entities: tuple[str, ...]
    matched_entities: tuple[str, ...]
    refilled_ids: tuple[str, ...] = ()
    retrieval_mode: str = "hook"
    cwd_unmatched: bool = False


def resolve_scope(policy: PolicyContext) -> set[str]:
    if policy.query_entities:
        return set(policy.query_entities)
    if policy.retrieval_mode == "explicit":
        return set(policy.cwd_entities)
    if policy.has_personal_or_decision:
        return set()
    return set(policy.cwd_entities or policy.sliding_entities)


SCOPED_TYPES = ("hard_constraint", "project_decision")


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str
    decay_weight: float
    type_weight: float


def has_personal_or_decision_intent(query: str) -> bool:
    """Signal P: first-person self-reference / personal state (never bare generic decision nouns)."""
    if not query:
        return False
    if has_personal_signal(query):
        return True
    return bool(EMOTION_EXPLICIT_RE.search(query))


def build_policy_context(
    query: str,
    registry: EntityRegistry | None = None,
    workspace_paths: Sequence[str] = (),
    sliding_entities: Sequence[str] = (),
    retrieval_mode: str = "hook",
) -> PolicyContext:
    """Compute orthogonal Signal P and Signal E = query_ents ∪ cwd_ents ∪ sliding_ents."""
    if retrieval_mode not in ("hook", "explicit"):
        raise ValueError("invalid retrieval mode")
    q_ents = tuple(registry.match_text(query)) if registry is not None else ()
    c_ents = tuple(registry.match_workspace(workspace_paths)) if registry is not None else ()
    s_ents = tuple(dict.fromkeys(str(e).strip() for e in sliding_entities if str(e).strip()))

    merged: list[str] = []
    for eid in (*q_ents, *c_ents, *s_ents):
        if eid not in merged:
            merged.append(eid)

    return PolicyContext(
        has_personal_or_decision=has_personal_or_decision_intent(query),
        has_emotion_signal=bool(EMOTION_EXPLICIT_RE.search(query or "")),
        query_entities=q_ents,
        cwd_entities=c_ents,
        sliding_entities=s_ents,
        matched_entities=tuple(merged),
        retrieval_mode=retrieval_mode,
        cwd_unmatched=bool(any(str(w).strip() for w in workspace_paths) and not c_ents),
    )


def type_recency_decay(
    memory_type: str,
    doc_date: str,
    today: date | None = None,
    entity_route_fact: bool = False,
) -> float:
    """Compute type-differentiated time decay per V4 §2.4 table."""
    mtype = (memory_type or "legacy_untyped").strip().lower()
    if mtype == "hard_constraint":
        return 1.0
    half_life = 45.0 if (entity_route_fact and mtype in ("fact", "milestone")) else TYPE_HALF_LIFE_DAYS.get(mtype, 45.0)
    if half_life <= 0.0:
        return 1.0
    ref = today or now_local().date()
    try:
        parsed = datetime.strptime(doc_date, "%Y-%m-%d").date()
    except ValueError:
        return 0.85
    age_days = max(0, (ref - parsed).days)
    return 0.72 + 0.28 * (0.5 ** (age_days / max(1.0, half_life)))


def evaluate_candidate_policy(
    memory_type: str,
    cand_entity_ids: Sequence[str],
    doc_date: str,
    policy_ctx: PolicyContext,
    searchable_text: str = "",
    registry: EntityRegistry | None = None,
    today: date | None = None,
) -> PolicyDecision:
    """Evaluate V4 §2.4 orthogonal two-signal (P OR E) admission rule for one candidate."""
    mtype = (memory_type or "legacy_untyped").strip().lower()
    p_sig = policy_ctx.has_personal_or_decision
    e_set = set(policy_ctx.matched_entities)
    c_ents = {str(e).strip() for e in cand_entity_ids if str(e).strip()}
    if policy_ctx.retrieval_mode == "explicit":
        scope = resolve_scope(policy_ctx)
        if scope and mtype in SCOPED_TYPES and c_ents and scope.isdisjoint(c_ents):
            return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)
        decay = 0.9 + 0.1 * type_recency_decay("fact", doc_date, today)
        return PolicyDecision(True, "allowed:explicit_search", decay, 1.0)
    ent_hit = bool(e_set and (c_ents & e_set))

    # Pure generic technical query (P=False and E=empty): block ALL types in <0.01ms!
    if not p_sig and not e_set:
        return PolicyDecision(False, "blocked:pure_tech_howto", 0.0, 0.0)

    if mtype == "hard_constraint":
        if ent_hit:
            return PolicyDecision(True, "allowed:entity_hard_constraint", 1.0, 1.12)
        if p_sig:
            return PolicyDecision(True, "allowed:personal_hard_constraint", 1.0, 1.02)
        return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)

    if mtype == "project_decision":
        if ent_hit:
            return PolicyDecision(True, "allowed:entity_project_decision", type_recency_decay(mtype, doc_date, today), 1.06)
        if p_sig:
            return PolicyDecision(True, "allowed:personal_project_decision", type_recency_decay(mtype, doc_date, today), 1.0)
        return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)

    if mtype in ("fact", "milestone"):
        if ent_hit:
            return PolicyDecision(
                True,
                "allowed:entity_fact",
                type_recency_decay(mtype, doc_date, today, entity_route_fact=not p_sig),
                1.02 if p_sig else 1.0,
            )
        if p_sig:
            return PolicyDecision(True, "allowed:personal_fact", type_recency_decay(mtype, doc_date, today), 1.0)
        return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)

    if mtype == "emotional_pulse":
        if p_sig:
            boost = 1.08 if policy_ctx.has_emotion_signal else 0.96
            return PolicyDecision(True, "allowed:personal_emotional_pulse", type_recency_decay(mtype, doc_date, today), boost)
        return PolicyDecision(False, "blocked:pulse_suppressed_in_coding", 0.0, 0.0)

    if mtype == "personal_pattern":
        if ent_hit:
            return PolicyDecision(True, "allowed:entity_personal_pattern", type_recency_decay(mtype, doc_date, today), 0.98)
        if p_sig:
            return PolicyDecision(True, "allowed:personal_personal_pattern", type_recency_decay(mtype, doc_date, today), 0.96)
        return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)

    # legacy_untyped compatibility (V4 §2.4 last row)
    if p_sig:
        return PolicyDecision(True, "allowed:personal_legacy", type_recency_decay("legacy_untyped", doc_date, today), 0.95)
    if e_set and registry is not None and searchable_text:
        text_ents = set(registry.match_text(searchable_text))
        if text_ents & e_set:
            return PolicyDecision(
                True,
                "allowed:legacy_entity_text_match",
                type_recency_decay("legacy_untyped", doc_date, today),
                0.90,
            )
    return PolicyDecision(False, "blocked:entity_mismatch", 0.0, 0.0)
