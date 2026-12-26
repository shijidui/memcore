"""ONNX Bi-Encoder embedder and `.index/index.rev`-guarded NumPy matrix cache.

Zero `-wal` stat fingerprinting and zero persistent SQLite connections.
Caches full V4 metadata (memory_type, entity_ids, title, fact, inference) for single-RPC retrieval.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort


def load_tokenizer(tok_path: Path, *, max_length: int, pad_id: int = 0, pad_token: str | None = "[PAD]") -> Any:
    """Load tokenizer.json across both HuggingFace tokenizers 0.x and 1.x APIs."""
    import tokenizers as _tok

    tok = _tok.Tokenizer.from_file(str(tok_path))
    if hasattr(tok, "enable_truncation"):
        tok.enable_truncation(max_length=max_length)
        eff_pad = pad_token if pad_token is not None else (tok.id_to_token(pad_id) or "[PAD]")
        tok.enable_padding(pad_id=pad_id, pad_token=eff_pad)
        return tok
    tok.truncation = _tok.Truncation(max_length=max_length)
    eff_pad = pad_token if pad_token is not None else (tok.compile().id_to_token(pad_id) or "[PAD]")
    tok.padding = _tok.Padding(pad_id=pad_id, pad_token=eff_pad)
    return tok.compile()

from memcore.config import QUERY_PREFIX, MODEL_TAG, connect_sqlite_ro
from memcore.model_identity import Identity, ModelMismatch, fingerprint, index_identity, require_match
from memcore.retrieval.daemon_retrieve import run_daemon_retrieve
from memcore.retrieval.policy import PolicyContext
from memcore.retrieval.tokenizer import INACTIVE_RE, strip_provenance_comments
from memcore.state.entities import EntityRegistry
from memcore.storage.index_db import read_index_rev
from memcore.storage.obs_parser import compose_searchable_text, render_chunk_display


class Embedder:
    def __init__(self, model_dir: Path, *, query_prefix=QUERY_PREFIX,
                 model_tag=MODEL_TAG, pooling="cls") -> None:
        self.query_prefix = query_prefix
        self.model_tag = model_tag
        self.model_fingerprint = fingerprint(model_dir, query_prefix, pooling)
        tok_path = model_dir / "tokenizer.json"
        onnx_path = model_dir / "model_quantized.onnx"
        if not tok_path.is_file() or not onnx_path.is_file():
            raise FileNotFoundError(f"Missing model files under {model_dir}")

        self.tokenizer = load_tokenizer(tok_path, max_length=512, pad_id=0, pad_token="[PAD]")
        self.query_tokenizer = load_tokenizer(tok_path, max_length=192, pad_id=0, pad_token="[PAD]")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.session = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self.input_names = {inp.name for inp in self.session.get_inputs()}
        self.lock = threading.Lock()
        self.dim = 512

        if fingerprint(model_dir, query_prefix, pooling) != self.model_fingerprint:
            raise ModelMismatch("Files changed during model load")
        warm = self.embed_array(["预热模型"], is_query=True)
        if warm.shape[0] > 0:
            self.dim = int(warm.shape[1])

    def embed_array(self, texts: list[str], is_query: bool = False) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        prepared = [(self.query_prefix + t if is_query else t) for t in texts]
        tok = self.query_tokenizer if is_query else self.tokenizer
        with self.lock:
            encodings = tok.encode_batch(prepared)
            input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
            feed: dict[str, np.ndarray] = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.array([e.type_ids for e in encodings], dtype=np.int64)
            outputs = self.session.run(None, feed)

        cls_emb = outputs[0][:, 0, :].astype(np.float32)
        norms = np.linalg.norm(cls_emb, axis=1, keepdims=True)
        return cls_emb / np.maximum(norms, 1e-12)

    def embed(self, texts: list[str], is_query: bool = False) -> list[list[float]]:
        return self.embed_array(texts, is_query=is_query).tolist()


class ChunkMatrixCache:
    """In-memory contiguous (N, dim) float32 matrix synced solely via 8-byte `.index/index.rev`."""

    def __init__(self, db_path: Path, rev_path: Path, dim: int = 512,
                 model_tag=MODEL_TAG, model_fingerprint="", check_disk=None) -> None:
        self.identity = Identity(model_tag, model_fingerprint)
        self.check_disk = check_disk
        self.incompatible = False
        self.db_path = db_path
        self.rev_path = rev_path
        self.dim = dim
        self._lock = threading.Lock()
        self._loaded_rev: int = -1
        self._reload_count: int = 0
        self._matrix = np.zeros((0, dim), dtype=np.float32)
        self._meta: list[dict[str, Any]] = []
        self._id_to_idx: dict[str, int] = {}
        self.ensure_fresh(force=True)

    @property
    def loaded_rev(self) -> int:
        return max(0, self._loaded_rev)

    @property
    def reload_count(self) -> int:
        return self._reload_count

    def ensure_fresh(self, force: bool = False) -> int:
        cur_rev = read_index_rev(self.rev_path)
        if not force and cur_rev == self._loaded_rev:
            return int(self._matrix.shape[0])

        with self._lock:
            cur_rev = read_index_rev(self.rev_path)
            if not force and cur_rev == self._loaded_rev:
                return int(self._matrix.shape[0])

            if not self.db_path.is_file():
                self._matrix = np.zeros((0, self.dim), dtype=np.float32)
                self._meta = []
                self._id_to_idx = {}
                self._loaded_rev = cur_rev
                return 0

            conn: sqlite3.Connection | None = None
            try:
                conn = connect_sqlite_ro(self.db_path, timeout=0.5, busy_ms=300)
                conn.execute("BEGIN")
                require_match(index_identity(conn), self.identity)
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
                if "mem_id" in cols and "status" in cols:
                    raw_rows = conn.execute(
                        """
                        SELECT mem_id, doc_date, section, memory_type, entity_ids, title, fact, inference, dim, vec
                        FROM chunks WHERE status = 'active' AND vec IS NOT NULL
                        """
                    ).fetchall()
                    structured = True
                else:
                    raw_rows = conn.execute(
                        "SELECT chunk_id, doc_date, section, text, dim, vec FROM chunks WHERE vec IS NOT NULL"
                    ).fetchall()
                    structured = False
            except (sqlite3.Error, ModelMismatch):
                self.incompatible = True
                self._matrix = np.zeros((0, self.dim), dtype=np.float32)
                self._meta, self._id_to_idx = [], {}
                self._loaded_rev = -1
                return 0
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

            self.incompatible = False
            vecs: list[np.ndarray] = []
            meta: list[dict[str, Any]] = []
            id_to_idx: dict[str, int] = {}
            expected_bytes = self.dim * 4

            for row in raw_rows:
                if structured:
                    cid, doc_date, section, mtype, ent_s, title, fact, inf, row_dim, blob = row
                    disp = render_chunk_display(str(title or ""), str(fact or ""), str(inf or ""))
                    searchable = compose_searchable_text(str(title or ""), str(fact or ""))
                    eids = tuple(e.strip() for e in str(ent_s or "").split(",") if e.strip())
                    title_s, fact_s, inf_s = str(title or ""), str(fact or ""), str(inf or "")
                    mtype_s = str(mtype or "legacy_untyped")
                else:
                    cid, doc_date, section, raw_txt, row_dim, blob = row
                    if INACTIVE_RE.search(str(raw_txt or "")):
                        continue
                    disp, _ = strip_provenance_comments(str(raw_txt or ""))
                    searchable, eids = disp, ()
                    title_s, fact_s, inf_s, mtype_s = "", disp, "", "legacy_untyped"

                if not blob or len(blob) != expected_bytes or (row_dim and int(row_dim) != self.dim):
                    self.incompatible = True
                    continue
                if not disp or INACTIVE_RE.search(disp):
                    continue
                arr = np.frombuffer(blob, dtype=np.float32)
                id_to_idx[str(cid)] = len(meta)
                meta.append(
                    {
                        "mem_id": str(cid),
                        "doc_date": str(doc_date),
                        "section": str(section),
                        "memory_type": mtype_s,
                        "entity_ids": eids,
                        "title": title_s,
                        "fact": fact_s,
                        "inference": inf_s,
                        "searchable_text": searchable or disp,
                        "display_text": disp,
                    }
                )
                vecs.append(arr)

            self._matrix = (
                np.ascontiguousarray(np.vstack(vecs), dtype=np.float32)
                if vecs
                else np.zeros((0, self.dim), dtype=np.float32)
            )
            self._meta = meta
            self._id_to_idx = id_to_idx
            self._loaded_rev = cur_rev
            self._reload_count += 1
            return len(meta)

    def search(
        self,
        q_vec: np.ndarray,
        min_sim: float = 0.45,
        include_ids: list[str] | None = None,
        max_candidates: int = 96,
        dedup_thresh: float = 0.85,
    ) -> dict[str, Any]:
        """Legacy `op="search"` handler preserved for full M1/M2 backward compatibility."""
        self.ensure_fresh(force=False)
        with self._lock:
            if self.incompatible or (self.check_disk and self.check_disk() != self.identity):
                raise ModelMismatch("Rebuild required, use full text")
            matrix, meta, id_to_idx = self._matrix, self._meta, self._id_to_idx

        total = int(matrix.shape[0])
        if total == 0:
            return {"total_chunks": 0, "candidates": [], "dup_pairs": []}

        sims = matrix @ q_vec.reshape(-1)
        hit_mask = sims >= float(min_sim)
        for cid in include_ids or []:
            idx = id_to_idx.get(cid)
            if idx is not None:
                hit_mask[idx] = True

        cand_indices = np.flatnonzero(hit_mask)
        if cand_indices.size == 0:
            return {"total_chunks": total, "candidates": [], "dup_pairs": []}

        order = np.argsort(-sims[cand_indices])[:max_candidates]
        cand_indices = cand_indices[order]

        candidates = [
            {
                "chunk_id": meta[idx_i]["mem_id"],
                "mem_id": meta[idx_i]["mem_id"],
                "doc_date": meta[idx_i]["doc_date"],
                "section": meta[idx_i]["section"],
                "text": meta[idx_i]["display_text"],
                "vec_sim": round(float(sims[idx_i]), 6),
            }
            for idx_i in cand_indices.tolist()
        ]
        dup_pairs: list[list[str]] = []
        if cand_indices.size >= 2:
            sub_mat = matrix[cand_indices]
            rows_i, cols_j = np.where(np.triu((sub_mat @ sub_mat.T) >= float(dedup_thresh), k=1))
            for ri, cj in zip(rows_i.tolist(), cols_j.tolist()):
                dup_pairs.append([meta[int(cand_indices[ri])]["mem_id"], meta[int(cand_indices[cj])]["mem_id"]])
        return {"total_chunks": total, "candidates": candidates, "dup_pairs": dup_pairs}

    def retrieve(
        self,
        query: str,
        q_vec: np.ndarray,
        bm25_scores: dict[str, tuple[float, int]],
        policy_ctx: PolicyContext,
        registry: EntityRegistry | None = None,
        reranker: Any | None = None,
        exclude_ids: set[str] | None = None,
        min_vec_sim: float = 0.42,
        rrf_k: int = 60,
        rerank_min_score: float = 0.25,
        top_rerank: int = 6,
    ) -> dict[str, Any]:
        """V4 single-RPC five-layer retrieval funnel."""
        self.ensure_fresh(force=False)
        with self._lock:
            if self.incompatible or (self.check_disk and self.check_disk() != self.identity):
                raise ModelMismatch("Rebuild required, use full text")
            matrix, meta, id_to_idx = self._matrix, self._meta, self._id_to_idx
        return run_daemon_retrieve(
            matrix=matrix,
            meta=meta,
            id_to_idx=id_to_idx,
            query=query,
            q_vec=q_vec,
            bm25_scores=bm25_scores,
            policy_ctx=policy_ctx,
            registry=registry,
            reranker=reranker,
            exclude_ids=exclude_ids,
            min_vec_sim=min_vec_sim,
            rrf_k=rrf_k,
            rerank_min_score=rerank_min_score,
            top_rerank=top_rerank,
        )
