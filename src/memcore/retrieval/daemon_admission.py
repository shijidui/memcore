"""Evidence rules shared by the RPC and offline retrieval paths."""


def classify_explicit_candidate(
    raw_bm25_hits=0,
    raw_bm25_norm=0.0,
    z_sim=0.0,
    vsim=0.0,
    explicit_query_ent_hit=False,
    rr_p=None,
    eff_min_rr=0.25,
    *,
    informative_hits=None,
    informative_total=None,
    lexical_only=False,
):
    hits, norm = raw_bm25_hits, raw_bm25_norm
    # Reject pure-stopword lexical matches before legacy BM25 overlap rules can admit them.
    if informative_hits is not None:
        if informative_hits == 0:
            if lexical_only or (vsim == 0.0 and not explicit_query_ent_hit and rr_p is None):
                return "none"
            hits, norm = 0, 0.0
        elif lexical_only and hits > informative_hits:
            norm = round(norm * (informative_hits / hits), 6)
            hits = informative_hits

    if ((hits >= 2 and norm >= 0.35) or (hits >= 1 and norm >= 0.48)
            or (z_sim >= 1.40 and ((vsim >= 0.42 and hits >= 1) or vsim >= 0.50))
            or (vsim >= 0.56 and z_sim >= 0.80)
            or (explicit_query_ent_hit and (hits >= 1 or vsim >= 0.42))
            or (rr_p is not None and rr_p >= eff_min_rr)):
        return "anchor"

    if informative_hits is not None and informative_hits >= 1:
        total = int(informative_total or 0)
        cov = (informative_hits / total) if total > 0 else 0.0
        if lexical_only:
            if cov >= 0.50 or (informative_hits >= 2 and norm >= 0.30):
                return "anchor"
            return "support"
        if total in (1, 2) and informative_hits == total:
            return "anchor"

    if ((z_sim >= 1.00 and vsim >= 0.36) or (hits >= 2 and norm >= 0.24)
            or (z_sim >= 0.75 and vsim >= 0.38 and hits >= 1)):
        return "support"
    return "none"


def has_anchor(candidates):
    return any(c.get("evidence_tier") in ("anchor", "replacement") for c in candidates)


def admit_hook_candidate(policy_ctx, explicit_query_ent_hit, ambient_ent_hit, topic_ent_hit,
                         z_sim, vsim, bm25_hits, bm25_norm, rr_p, eff_min_rr):
    if rr_p is not None:
        strong_bi_lex = z_sim >= 2.20 and vsim >= 0.54 and bm25_hits >= 2 and rr_p >= 0.12
        if explicit_query_ent_hit:
            keep = rr_p >= eff_min_rr or (rr_p >= 0.12 and z_sim >= 1.80 and bm25_hits >= 2)
        elif ambient_ent_hit and not policy_ctx.has_personal_or_decision:
            keep = z_sim >= 1.60 and (rr_p >= max(0.35, eff_min_rr) or strong_bi_lex)
        else:
            keep = (rr_p >= eff_min_rr and z_sim >= 0.90) or strong_bi_lex
    else:
        if explicit_query_ent_hit:
            keep = (z_sim >= 1.80 and vsim >= 0.46) or (bm25_hits >= 2 and vsim >= 0.44 and z_sim >= 1.25)
        elif policy_ctx.has_personal_or_decision and topic_ent_hit:
            keep = (z_sim >= 2.15 and vsim >= 0.48) or (z_sim >= 1.80 and vsim >= 0.45 and bm25_hits >= 1)
        elif policy_ctx.has_personal_or_decision:
            keep = (
                (z_sim >= 2.65 and vsim >= 0.49)
                or (z_sim >= 2.00 and vsim >= 0.46 and bm25_hits >= 2)
                or (bm25_hits >= 3 and bm25_norm >= 0.48 and vsim >= 0.42)
            )
        elif ambient_ent_hit:
            keep = (
                (z_sim >= 2.85 and ((vsim >= 0.58 and bm25_hits >= 1) or vsim >= 0.64))
                or (z_sim >= 2.25 and vsim >= 0.55 and bm25_hits >= 2)
                or (z_sim >= 1.50 and vsim >= 0.78 and bm25_hits >= 3 and bm25_norm >= 0.60)
            )
        else:
            keep = z_sim >= 2.85 and ((vsim >= 0.58 and bm25_hits >= 1) or vsim >= 0.64)

    return keep
