"""Pure stdlib local IPC client for the embedding & vector search daemon.

Zero heavy dependencies (no numpy/onnxruntime/tokenizers).
"""

from __future__ import annotations

from contextvars import ContextVar
import array
import socket
from pathlib import Path
from typing import Any

from memcore.platform.ipc import endpoint_path, exchange


daemon_protocol_mismatch = ContextVar("daemon_protocol_mismatch", default=False)
daemon_timeout = ContextVar("daemon_timeout", default=False)


def daemon_rpc(
    req: dict[str, Any],
    sock_path: Path,
    timeout: float = 0.25,
    *, transport: str | None = None,
) -> dict[str, Any] | None:
    daemon_timeout.set(False)
    try:
        return exchange(sock_path, req, timeout, transport)
    except (socket.timeout, TimeoutError):
        daemon_timeout.set(True)
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def health_via_daemon(sock_path: Path, timeout: float = 0.5, *, transport=None) -> dict[str, Any] | None:
    resp = daemon_rpc({"op": "health"}, sock_path=endpoint_path(sock_path, transport), timeout=timeout)
    if not resp or not resp.get("ok"):
        return None
    return resp


def embed_via_daemon(
    texts: list[str],
    sock_path: Path,
    is_query: bool = False,
    timeout: float = 0.25,
) -> list[list[float]] | None:
    if not texts:
        return None
    resp = daemon_rpc(
        {"op": "embed", "texts": texts, "is_query": is_query},
        sock_path=sock_path,
        timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return None
    vecs = resp.get("vectors")
    if isinstance(vecs, list) and len(vecs) == len(texts):
        return vecs
    return None


def embed_via_daemon_checked(texts, sock_path, is_query=False, timeout=0.25, *, expected):
    """Validate the actual payload, even when the preceding health check passed."""
    from memcore.model_identity import ModelMismatch, response_identity, require_match
    resp = daemon_rpc({"op": "embed", "texts": texts, "is_query": is_query}, sock_path, timeout)
    if not resp or not resp.get("ok"):
        raise ModelMismatch("Embedding request failed")
    actual = response_identity(resp)
    require_match(expected, actual)
    vectors = resp.get("vectors")
    if not isinstance(vectors, list) or len(vectors) != len(texts) or any(
        not isinstance(v, list) or not v or len(v) != resp.get("dim") for v in vectors
    ):
        return None, actual
    return vectors, actual


def checked_query_vector(conn, query, sock_path, timeout):
    import sqlite3
    from memcore.model_identity import ModelMismatch, index_identity
    try:
        vecs, _ = embed_via_daemon_checked(
            [query], sock_path, True, timeout, expected=index_identity(conn))
        return vecs[0] if vecs else None
    except (sqlite3.Error, ModelMismatch):
        return None


def notify_daemon_reload(sock_path: Path, timeout: float = 0.3) -> bool:
    resp = daemon_rpc({"op": "reload"}, sock_path=sock_path, timeout=timeout)
    return bool(resp and resp.get("ok"))


def _matches_query_index(conn, response):
    """Check the caller's snapshot too, in case the socket or index changed during RPC."""
    import sqlite3
    from memcore.model_identity import ModelMismatch, index_identity, require_match, response_identity
    try:
        require_match(index_identity(conn), response_identity(response))
        return True
    except (ModelMismatch, sqlite3.Error):
        return False


def search_via_daemon(
    query: str,
    sock_path: Path,
    min_sim: float = 0.45,
    include_ids: list[str] | None = None,
    dedup_thresh: float = 0.85,
    timeout: float = 0.25,
    index_conn=None,
) -> dict[str, Any] | None:
    resp = daemon_rpc(
        {
            "op": "search",
            "query": query,
            "min_sim": min_sim,
            "include_ids": include_ids or [],
            "dedup_thresh": dedup_thresh,
        },
        sock_path=sock_path,
        timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return None
    if index_conn is not None and not _matches_query_index(index_conn, resp):
        return None
    if isinstance(resp.get("candidates"), list):
        return resp
    return None


def retrieve_via_daemon(
    query: str,
    sock_path: Path,
    bm25_scores: dict[str, tuple[float, int]],
    policy_ctx: dict[str, Any],
    exclude_ids: set[str] | None = None,
    min_vec_sim: float = 0.42,
    rrf_k: int = 60,
    rerank_min_score: float = 0.25,
    top_rerank: int = 6,
    use_reranker: bool = True,
    timeout: float = 0.5,
    index_conn=None,
    retrieval_mode: str = "hook",
    vec_route_k: int = 30,
    coarse_k: int = 12,
    refilled_limit: int = 30,
) -> dict[str, Any] | None:
    """Single-RPC V4 five-layer retrieval request (`op="retrieve"`)."""
    daemon_protocol_mismatch.set(False)
    resp = daemon_rpc(
        {
            "op": "retrieve",
            "retrieval_mode": retrieval_mode,
            "vec_route_k": vec_route_k,
            "coarse_k": coarse_k,
            "refilled_limit": refilled_limit,
            "query": query,
            "bm25_scores": {k: [v[0], v[1]] for k, v in bm25_scores.items()},
            "policy_ctx": policy_ctx,
            "exclude_ids": sorted(exclude_ids or ()),
            "min_vec_sim": min_vec_sim,
            "rrf_k": rrf_k,
            "rerank_min_score": rerank_min_score,
            "top_rerank": int(top_rerank),
            "use_reranker": use_reranker,
        },
        sock_path=sock_path,
        timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return None
    if retrieval_mode == "explicit" and resp.get("retrieval_mode_applied") != "explicit":
        daemon_protocol_mismatch.set(True)
        return None
    if index_conn is not None and not _matches_query_index(index_conn, resp):
        return None
    if isinstance(resp.get("candidates"), list):
        return resp
    return None


def pack_vec(vec: list[float]) -> bytes:
    return array.array("f", vec).tobytes()


def unpack_vec(blob: bytes) -> array.array[float]:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def dot_product(a: list[float], b: array.array[float]) -> float:
    return sum(x * y for x, y in zip(a, b))
