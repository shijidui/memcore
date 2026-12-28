"""Read-only daemon columns. Import only on the NumPy side of the RPC."""
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np

from memcore.retrieval.policy import TYPE_HALF_LIFE_DAYS, SCOPED_TYPES, resolve_scope

_CODES = {name: i for i, name in enumerate(TYPE_HALF_LIFE_DAYS)}
_LEGACY = _CODES["legacy_untyped"]
_PULSE = _CODES["emotional_pulse"]


def _readonly(array):
    array.flags.writeable = False
    return array


@dataclass(frozen=True, slots=True)
class CacheSnapshot:
    matrix: np.ndarray
    meta: tuple[Mapping, ...]
    id_to_idx: Mapping[str, int]
    type_codes: np.ndarray
    entity_postings: Mapping[str, np.ndarray]
    has_entities: np.ndarray
    legacy_untyped_indices: np.ndarray

    @classmethod
    def build(cls, matrix, meta):
        """Take ownership of the load buffer and freeze all published columns."""
        ids, rows = {}, []
        postings = defaultdict(list)
        codes = np.empty(len(meta), dtype=np.uint8)
        linked = np.zeros(len(meta), dtype=bool)
        for i, item in enumerate(meta):
            ids[item["mem_id"]] = i
            kind = (item["memory_type"] or "").strip().lower()
            codes[i] = _CODES.get(kind, _LEGACY)
            entities = tuple(str(e).strip() for e in item["entity_ids"] if str(e).strip())
            linked[i] = bool(entities)
            for entity in entities:
                postings[entity].append(i)
            rows.append(MappingProxyType(dict(item, entity_ids=entities)))
        assert matrix.shape[0] == len(meta) == len(ids)
        columns = {key: _readonly(np.asarray(indices, dtype=np.intp)) for key, indices in postings.items()}
        return cls(_readonly(matrix), tuple(rows), MappingProxyType(ids), _readonly(codes),
                   MappingProxyType(columns), _readonly(linked), _readonly(np.flatnonzero(codes == _LEGACY)))


def _entity_mask(snapshot, entities):
    mask = np.zeros(len(snapshot.meta), dtype=bool)
    for entity in entities:
        group = snapshot.entity_postings.get(entity)
        if group is not None:
            mask[group] = True
    return mask


def _match_legacy(snapshot, mask, entities, registry, eligible, *, route=False):
    if entities and registry is not None:
        for i in snapshot.legacy_untyped_indices:
            if eligible[i] and not mask[i]:
                # Policy normalizes unknown types to legacy. The original entity
                # route expands text only for the literal legacy tag.
                if route and snapshot.meta[i]["memory_type"] != "legacy_untyped":
                    continue
                text = snapshot.meta[i]["searchable_text"]
                if text and not entities.isdisjoint(registry.match_text(text)):
                    mask[i] = True


def build_allowed_mask(snapshot, policy_ctx, registry=None, exclude_ids=None):
    eligible = np.ones(len(snapshot.meta), dtype=bool)
    for mid in exclude_ids or ():
        i = snapshot.id_to_idx.get(mid)
        if i is not None:
            eligible[i] = False
    if policy_ctx.retrieval_mode == "explicit":
        scope = resolve_scope(policy_ctx)
        if not scope:
            return eligible, 0
        blocked = eligible & snapshot.has_entities & ~_entity_mask(snapshot, scope)
        blocked &= np.isin(snapshot.type_codes, [_CODES[k] for k in SCOPED_TYPES])
        return eligible & ~blocked, int(np.count_nonzero(blocked))
    if policy_ctx.has_personal_or_decision:
        return eligible, 0
    entities = set(policy_ctx.matched_entities)
    allowed = _entity_mask(snapshot, entities)
    allowed[snapshot.legacy_untyped_indices] = False
    allowed &= eligible & (snapshot.type_codes != _PULSE)
    _match_legacy(snapshot, allowed, entities, registry, eligible)
    return allowed, int(np.count_nonzero(eligible) - np.count_nonzero(allowed))


def select_top_k_indices(scores, allowed_indices, meta, k, min_val):
    if k <= 0:
        return []
    indices = np.asarray(allowed_indices, dtype=np.intp)
    values = scores[indices]
    indices = indices[values >= min_val]
    if len(indices) > k:
        values = scores[indices]
        cut = np.partition(values, -k)[-k]
        indices = indices[values >= cut]
    return sorted(indices.tolist(), key=lambda i: (-float(scores[i]), meta[i]["mem_id"]))[:k]


def entity_top_k(snapshot, allowed, sims, bm25, ctx, registry, limit=30):
    entities = (set(ctx.query_entities).union(ctx.sliding_entities)
                if ctx.has_personal_or_decision else set(ctx.matched_entities))
    if ctx.retrieval_mode == "explicit":
        entities = resolve_scope(ctx)
    if not entities:
        return []
    mask = _entity_mask(snapshot, entities) & allowed
    _match_legacy(snapshot, mask, entities, registry, allowed, route=True)
    # Scalar route 3 compares Python floats and adds the lexical boost in float64.
    scores = sims.astype(np.float64)
    hits = mask & (scores >= 0.36)
    for mid, (_, overlap) in bm25.items():
        i = snapshot.id_to_idx.get(mid)
        if i is not None and mask[i]:
            scores[i] += 0.08 * min(int(overlap), 4)
            if int(overlap) >= 1:
                hits[i] = True
    return select_top_k_indices(scores, np.flatnonzero(hits), snapshot.meta, limit, -np.inf)
