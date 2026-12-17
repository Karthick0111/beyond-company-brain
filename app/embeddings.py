"""Text embeddings for semantic search.

The default runs a small model locally (fastembed, ONNX, CPU), so document and
question text never leave the deployment. Set CB_EMBEDDINGS=off for keyword-only
search. If the model cannot be loaded the app logs a warning and carries on with
keyword search.
"""
from __future__ import annotations

import logging
import threading
from typing import Protocol

import numpy as np

from .config import settings

log = logging.getLogger("company_brain.embeddings")


class Embedder(Protocol):
    name: str  # stored with each vector; changing it triggers re-embedding

    def embed_passages(self, texts: list[str]) -> np.ndarray: ...  # (n, dim) float32, unit length
    def embed_query(self, text: str) -> np.ndarray: ...  # (dim,) float32, unit length


def _unit(m: np.ndarray) -> np.ndarray:
    m = np.asarray(m, dtype=np.float32)
    norms = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


class LocalEmbedder:
    def __init__(self, model_name: str):
        from fastembed import TextEmbedding

        self.name = model_name
        self._model = TextEmbedding(model_name)
        self._lock = threading.Lock()  # one inference at a time keeps CPU and memory predictable

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        with self._lock:
            return _unit(np.array(list(self._model.passage_embed(texts, batch_size=32))))

    def embed_query(self, text: str) -> np.ndarray:
        with self._lock:
            return _unit(np.array(list(self._model.query_embed(text)))[0])


_embedder: Embedder | None = None
_tried = False
_load_lock = threading.Lock()


def get() -> Embedder | None:
    """The active embedder, loading it on first use. None means keyword-only search."""
    global _embedder, _tried
    if _tried:
        return _embedder
    with _load_lock:
        if not _tried:
            if settings.embeddings == "local":
                try:
                    _embedder = LocalEmbedder(settings.embedding_model)
                except Exception:
                    log.exception("Could not load embedding model %s; using keyword search only", settings.embedding_model)
            _tried = True
    return _embedder


def use(embedder: Embedder | None) -> None:
    """Replace the embedder (tests, or a custom backend)."""
    global _embedder, _tried
    _embedder, _tried = embedder, True


class LocalReranker:
    """Reads the question and a passage together and scores how well the passage answers it.
    Slower than comparing embeddings, so it only re-orders a handful of top candidates."""

    def __init__(self, model_name: str):
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self.name = model_name
        self._model = TextCrossEncoder(model_name)
        self._lock = threading.Lock()

    def scores(self, query: str, passages: list[str]) -> list[float]:
        with self._lock:
            return [float(s) for s in self._model.rerank(query, passages)]


_reranker = None
_rerank_tried = False


def reranker():
    """The active reranker, or None. Only used together with local semantic search."""
    global _reranker, _rerank_tried
    if _rerank_tried:
        return _reranker
    with _load_lock:
        if not _rerank_tried:
            if settings.embeddings == "local" and settings.rerank == "local":
                try:
                    _reranker = LocalReranker(settings.rerank_model)
                except Exception:
                    log.exception("Could not load reranking model %s; search results keep their first-pass order", settings.rerank_model)
            _rerank_tried = True
    return _reranker


def use_reranker(model) -> None:
    """Replace the reranker (tests, or a custom backend)."""
    global _reranker, _rerank_tried
    _reranker, _rerank_tried = model, True
