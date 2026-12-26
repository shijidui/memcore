"""Server-side robust score estimates and reciprocal rank fusion."""
from __future__ import annotations

import math
import numpy as np

PRIOR_N = 10.0
PRIOR_MEAN = 0.38
PRIOR_STD = 0.060
MIN_SIGMA = 0.045
MAD_TO_STD = 1.4826


def _strict_rrf_ranks(rank_lists: list[list[str]], k: int = 60) -> dict[str, float]:
    """Strict RRF: unadmitted documents contribute 0 (no synthetic rank penalty)."""
    scores: dict[str, float] = {}
    for ranked in rank_lists:
        for rank_idx, mid in enumerate(ranked, 1):
            scores[mid] = scores.get(mid, 0.0) + (1.0 / (k + rank_idx))
    return scores


def _bayesian_bg_stats(sims: np.ndarray) -> tuple[float, float]:
    """Compute robust Bayesian-shrunk background cosine location & scale (median / MAD).

    Using median and 1.4826*MAD prevents 1..5 true-positive outliers on small vaults
    (20..80 chunks) from inflating sample mean/variance and self-masking their Z-scores.
    """
    n = float(sims.size)
    if n <= 0.0:
        return PRIOR_MEAN, max(PRIOR_STD, MIN_SIGMA)
    sample_med = float(np.median(sims))
    mad_std = float(np.median(np.abs(sims - sample_med))) * MAD_TO_STD
    mu = (n * sample_med + PRIOR_N * PRIOR_MEAN) / (n + PRIOR_N)
    prior_var = PRIOR_STD * PRIOR_STD
    sample_var = mad_std * mad_std
    ss_total = (
        n * (sample_var + (sample_med - mu) ** 2)
        + PRIOR_N * (prior_var + (PRIOR_MEAN - mu) ** 2)
    )
    shrunk_std = math.sqrt(max(0.0, ss_total / (n + PRIOR_N)))
    return mu, max(shrunk_std, MIN_SIGMA)
