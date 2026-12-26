"""Pluggable local ONNX Cross-Encoder Reranker with dynamic batch padding.

Loaded ONLY inside the long-lived Daemon process (never imported by Hook CLI).
Dynamically pads each mini-batch to the actual longest pair (capped at `max_length=256`)
to minimize Apple M4 CPU inference latency.
"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path

import numpy as np
import onnxruntime as ort

from memcore.retrieval.daemon_engine import load_tokenizer


def _resolve_onnx_path(model_dir: Path) -> Path:
    for rel in ("onnx/model_quantized.onnx", "model_quantized.onnx", "onnx/model.onnx", "model.onnx"):
        cand = model_dir / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"No ONNX reranker model found under {model_dir}")


def _resolve_pad_id(model_dir: Path) -> int:
    cfg_path = model_dir / "config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg.get("pad_token_id"), int):
                return int(cfg["pad_token_id"])
        except Exception:
            pass
    return 0


def _sigmoid(x: np.ndarray) -> np.ndarray:
    clipped = np.clip(x.astype(np.float64), -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-clipped))


class CrossEncoderReranker:
    """Dynamic-padding ONNX Cross-Encoder returning calibrated `[0, 1]` relevance probabilities."""

    def __init__(
        self,
        model_dir: Path,
        max_length: int = 256,
        intra_threads: int = 4,
        providers: list[str] | None = None,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser().resolve()
        tok_path = self.model_dir / "tokenizer.json"
        onnx_path = _resolve_onnx_path(self.model_dir)
        if not tok_path.is_file():
            raise FileNotFoundError(f"Missing tokenizer.json under {self.model_dir}")

        self.model_name = self.model_dir.name
        self.onnx_path = onnx_path
        self.max_length = int(max_length)
        pad_id = _resolve_pad_id(self.model_dir)
        # Dynamic batch padding: `length=None` pads only to current batch max length!
        self.tokenizer = load_tokenizer(tok_path, max_length=self.max_length, pad_id=pad_id, pad_token=None)

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(intra_threads))
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.providers = providers or ["CPUExecutionProvider"]
        self.session = ort.InferenceSession(
            str(onnx_path),
            sess_options=opts,
            providers=self.providers,
        )
        self.input_names = {inp.name for inp in self.session.get_inputs()}
        self.lock = threading.Lock()

        # Warm-up one short pair so first real query avoids cold JIT latency
        self.score("预热查询", ["预热文档内容"])

    def score(self, query: str, docs: list[str]) -> list[float]:
        """Score `(query, doc)` pairs in a single dynamically padded batch, returning `[0, 1]` probs."""
        if not docs:
            return []
        pairs = [(query, d) for d in docs]
        with self.lock:
            encodings = self.tokenizer.encode_batch(pairs)
            input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)
            feed: dict[str, np.ndarray] = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.array([e.type_ids for e in encodings], dtype=np.int64)
            outputs = self.session.run(None, feed)

        logits = np.asarray(outputs[0])
        if logits.ndim == 2 and logits.shape[1] == 1:
            probs = _sigmoid(logits[:, 0])
        elif logits.ndim == 2 and logits.shape[1] >= 2:
            # Binary classification logits -> softmax positive class probability
            shifted = logits[:, :2] - np.max(logits[:, :2], axis=1, keepdims=True)
            exps = np.exp(shifted)
            probs = exps[:, 1] / np.maximum(np.sum(exps, axis=1), 1e-12)
        else:
            probs = _sigmoid(logits.reshape(-1))

        return [round(float(p), 6) if math.isfinite(float(p)) else 0.0 for p in probs.tolist()]
