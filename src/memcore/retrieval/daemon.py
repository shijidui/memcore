"""Local IPC server & CLI for MemCore local ONNX embedding + reranking daemon."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

import memcore
from memcore import model_identity as models
from memcore.config import VaultPaths, load_config
from memcore.platform.ipc import LocalServerMixin
from memcore.timeutil import vault_clock
from memcore.retrieval.daemon_engine import ChunkMatrixCache, Embedder
from memcore.retrieval.policy import PolicyContext
from memcore.state.entities import EntityRegistry


def _parse_policy_ctx(raw: Any, mode="hook", refilled_limit=30) -> PolicyContext:
    if not isinstance(raw, dict):
        raw = {}
    return PolicyContext(
        has_personal_or_decision=bool(raw.get("has_personal_or_decision", False)),
        has_emotion_signal=bool(raw.get("has_emotion_signal", False)),
        query_entities=tuple(str(x) for x in (raw.get("query_entities") or [])),
        cwd_entities=tuple(str(x) for x in (raw.get("cwd_entities") or [])),
        sliding_entities=tuple(str(x) for x in (raw.get("sliding_entities") or [])),
        matched_entities=tuple(str(x) for x in (raw.get("matched_entities") or [])),
        refilled_ids=tuple(str(x) for x in (raw.get("refilled_ids") or [])[:refilled_limit]),
        retrieval_mode=mode, cwd_unmatched=bool(raw.get("cwd_unmatched")),
    )


class EmbedRequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.serve(self.server.paths)

    @vault_clock
    def serve(self, paths):
        while True:
            try:
                raw = self.rfile.readline(4 * 1024 * 1024)
            except (ConnectionResetError, BrokenPipeError, OSError):
                break
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                if not self.server.authorized(req):
                    self.wfile.write(b'{"ok":false,"error":"unauthorized"}\n')
                    self.wfile.flush()
                    continue
                op = req.get("op")
                embedder: Embedder = self.server.embedder  # type: ignore[attr-defined]
                cache: ChunkMatrixCache = self.server.cache  # type: ignore[attr-defined]
                reranker: Any = self.server.reranker  # type: ignore[attr-defined]
                registry: EntityRegistry | None = self.server.registry  # type: ignore[attr-defined]

                if op == "health":
                    cached = cache.ensure_fresh(force=False)
                    resp: dict[str, Any] = {
                        "ok": True,
                        "model": embedder.model_tag,
                        "model_fingerprint": embedder.model_fingerprint,
                        "capabilities": ["explicit_v1"],
                        "package_path": memcore.__file__,
                        "version": memcore.__version__,
                        "dim": embedder.dim,
                        "cached_chunks": cached,
                        "index_rev": cache.loaded_rev,
                        "reload_count": cache.reload_count,
                        "reranker": reranker.model_name if reranker is not None else None,
                        "started_at": round(float(self.server.started_at), 3),  # type: ignore[attr-defined]
                        "pid": int(self.server.pid),  # type: ignore[attr-defined]
                    }
                elif op == "reload":
                    cached = cache.ensure_fresh(force=True)
                    resp = {
                        "ok": True,
                        "cached_chunks": cached,
                        "index_rev": cache.loaded_rev,
                        "reload_count": cache.reload_count,
                    }
                elif op == "embed":
                    texts = req.get("texts")
                    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
                        resp = {"ok": False, "error": "invalid texts"}
                    else:
                        vecs = embedder.embed(texts, is_query=bool(req.get("is_query", False)))
                        resp = {"ok": True, "dim": embedder.dim, "vectors": vecs,
                                "model_tag": embedder.model_tag, "model_fingerprint": embedder.model_fingerprint}
                elif op == "search":
                    query = req.get("query")
                    if not isinstance(query, str) or not query.strip():
                        resp = {"ok": False, "error": "invalid query"}
                    else:
                        raw_inc = req.get("include_ids")
                        include_ids = [str(x) for x in raw_inc if isinstance(x, str)] if isinstance(raw_inc, list) else None
                        q_arr = embedder.embed_array([query], is_query=True)
                        resp = {
                            "ok": True,
                            **cache.search(
                                q_arr[0],
                                min_sim=float(req.get("min_sim", 0.45)),
                                include_ids=include_ids,
                                dedup_thresh=float(req.get("dedup_thresh", 0.85)),
                            ),
                        }
                elif op == "retrieve":
                    query = req.get("query")
                    if not isinstance(query, str) or not query.strip():
                        resp = {"ok": False, "error": "invalid query"}
                    else:
                        raw_bm25 = req.get("bm25_scores") or {}
                        bm25_map: dict[str, tuple[float, int]] = {}
                        if isinstance(raw_bm25, dict):
                            for k, v in raw_bm25.items():
                                if isinstance(v, (list, tuple)) and len(v) >= 2:
                                    bm25_map[str(k)] = (float(v[0]), int(v[1]))
                        mode = req.get("retrieval_mode", "hook")
                        if mode not in ("hook", "explicit"):
                            raise ValueError("invalid retrieval mode")
                        p_ctx = _parse_policy_ctx(req.get("policy_ctx"), mode, int(req.get("refilled_limit", 30)))
                        excl = {str(x) for x in (req.get("exclude_ids") or []) if isinstance(x, str)}
                        q_arr = embedder.embed_array([query], is_query=True)
                        use_rr = bool(req.get("use_reranker", True))
                        res = cache.retrieve(
                            query=query,
                            q_vec=q_arr[0],
                            bm25_scores=bm25_map,
                            policy_ctx=p_ctx,
                            registry=registry,
                            reranker=reranker if use_rr else None,
                            exclude_ids=excl,
                            min_vec_sim=float(req.get("min_vec_sim", 0.42)),
                            rrf_k=int(req.get("rrf_k", 60)),
                            rerank_min_score=float(req.get("rerank_min_score", 0.25)),
                            vec_route_k=int(req.get("vec_route_k", 30)),
                            coarse_k=int(req.get("coarse_k", 12)),
                            top_rerank=int(req.get("top_rerank", 6)),
                        )
                        resp = {"ok": True, "retrieval_mode_applied": mode, **res}
                else:
                    resp = {"ok": False, "error": f"unknown op: {op}"}
                if op in ("search", "retrieve") and resp["ok"]:
                    resp.update(model_tag=embedder.model_tag, model_fingerprint=embedder.model_fingerprint)
            except Exception as exc:
                resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

            out = (json.dumps(resp, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            try:
                self.wfile.write(out)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                break


class EmbedServer(LocalServerMixin, socketserver.ThreadingTCPServer):

    def __init__(
        self,
        sock_path: Path,
        embedder: Embedder,
        cache: ChunkMatrixCache,
        reranker: Any | None = None,
        registry: EntityRegistry | None = None,
        *, transport: str | None = None,
    ) -> None:
        self.paths = VaultPaths.from_dir(sock_path.parent.parent if sock_path.parent.name == ".index" else sock_path.parent)
        self.embedder = embedder
        self.cache = cache
        self.reranker = reranker
        self.registry = registry
        self.started_at = time.time()
        self.pid = os.getpid()
        super().__init__(sock_path, EmbedRequestHandler, transport)


EmbedUnixServer = EmbedServer  # legacy import


def run_daemon(
    vault_dir: Path | str | None = None,
    model_dir: Path | str | None = None,
    sock_path: Path | str | None = None,
    reranker_dir: Path | str | None = None,
    reranker_provider: str | None = None,
    reranker_max_length: int | None = None,
    reranker_intra_threads: int | None = None,
    transport: str | None = None,
) -> int:
    paths = VaultPaths.from_dir(vault_dir)
    cfg = load_config(paths)
    rr_cfg = cfg.get("reranker") or {}
    eff_provider = reranker_provider or str(rr_cfg.get("provider", "CPUExecutionProvider"))
    eff_max_len = int(reranker_max_length) if reranker_max_length is not None else int(rr_cfg.get("max_length", 256))
    eff_threads = int(reranker_intra_threads) if reranker_intra_threads is not None else int(rr_cfg.get("intra_threads", 4))
    paths.index_dir.mkdir(parents=True, exist_ok=True)
    eff_model = models.model_dir(paths, cfg, model_dir)
    reranker_dir = reranker_dir or models.reranker_dir(paths, cfg)
    eff_sock = Path(sock_path).expanduser().resolve() if sock_path else paths.sock_path
    eff_sock.parent.mkdir(parents=True, exist_ok=True)
    db_path = (
        paths.index_db
        if paths.index_db.is_file()
        else (paths.legacy_db if paths.legacy_db.is_file() else paths.index_db)
    )

    registry: EntityRegistry | None = None
    ent_file = paths.state_dir / "entities.json"
    if ent_file.is_file():
        try:
            registry = EntityRegistry.from_file(ent_file)
        except Exception:
            registry = None

    reranker = None
    if reranker_dir:
        from memcore.retrieval.reranker import CrossEncoderReranker

        reranker = CrossEncoderReranker(
            Path(reranker_dir),
            max_length=eff_max_len,
            intra_threads=eff_threads,
            providers=[eff_provider],
        )

    v = cfg["vault"]
    embedder = Embedder(eff_model, query_prefix=v["query_prefix"], model_tag=v["embed_model_tag"],
                        pooling=v["embed_pooling"])
    cache = ChunkMatrixCache(db_path, paths.index_rev_file, embedder.dim, embedder.model_tag,
                             embedder.model_fingerprint, lambda: models.disk_identity(paths, model_dir))
    cached_n = cache.ensure_fresh(force=False)
    with EmbedServer(eff_sock, embedder, cache, reranker, registry, transport=transport) as server:
        return _serve(server, paths, cached_n)


def _serve(server, paths, cached_n):
    embedder, cache, reranker = server.embedder, server.cache, server.reranker
    server.paths = paths
    stop_event = threading.Event()
    exit_code = 0

    def _request_shutdown(code: int = 0) -> None:
        nonlocal exit_code
        if code:
            exit_code = code
        if not stop_event.is_set():
            stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    def _handle_sig(_signum: int, _frame: object) -> None:
        _request_shutdown(0)

    def _socket_watchdog() -> None:
        while not stop_event.wait(15.0):
            if not server.owns_endpoint():
                _request_shutdown(1)
                return

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    threading.Thread(target=_socket_watchdog, daemon=True).start()

    print(
        f"[embed-daemon] listening on {server.endpoint} model={embedder.model_tag} dim={embedder.dim} "
        f"cached_chunks={cached_n} index_rev={cache.loaded_rev} reload_count={cache.reload_count} "
        f"reranker={reranker.model_name if reranker else 'none'}",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        print("[embed-daemon] stopped", flush=True)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MemCore local ONNX embedding & reranking daemon.")
    parser.add_argument("--vault", default="", help="Vault directory override.")
    parser.add_argument("--model-dir", default="", help="ONNX Bi-Encoder model directory override.")
    parser.add_argument("--sock", default="", help="Local IPC path override.")
    parser.add_argument("--transport", choices=["unix", "tcp"])
    parser.add_argument("--reranker-dir", default="", help="Optional ONNX Cross-Encoder directory.")
    parser.add_argument("--reranker-provider", default="", help="ORT execution provider override.")
    parser.add_argument("--reranker-max-length", type=int, default=None)
    parser.add_argument("--reranker-intra-threads", type=int, default=None)
    args = parser.parse_args(argv)
    return run_daemon(
        vault_dir=args.vault or None,
        model_dir=args.model_dir or None,
        sock_path=args.sock or None,
        transport=args.transport,
        reranker_dir=args.reranker_dir or None,
        reranker_provider=args.reranker_provider or None,
        reranker_max_length=args.reranker_max_length,
        reranker_intra_threads=args.reranker_intra_threads,
    )
