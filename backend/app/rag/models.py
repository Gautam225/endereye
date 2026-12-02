"""The local embedding and reranking models, and the tokenizer that decides what fits.

Both run on the CPU through fastembed and are loaded once. Blocking: call from a worker thread.
"""

import logging
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
from tokenizers import Tokenizer

from app.rag.constants import EMBEDDING_DIM, MAX_EMBED_TOKENS, TooLongError
from app.rag.remote import RemoteConfig, RemoteEmbeddingError, RemoteEmbeddings

logger = logging.getLogger(__name__)

__all__ = [
    "EMBEDDING_DIM",
    "MAX_EMBED_TOKENS",
    "Embedder",
    "ModelConfig",
    "Reranker",
    "TooLongError",
]


@dataclass(frozen=True, slots=True)
class ModelConfig:
    embedding_model: str
    rerank_model: str
    cache_dir: Path
    remote: RemoteConfig | None = None  # set: vectors come from a hosted model, not this CPU


class Embedder:
    """Turns text into vectors, and counts tokens the way the embedding model does."""

    def __init__(
        self,
        model_name: str,
        cache_dir: Path,
        remote: RemoteEmbeddings | None = None,
        local: "Embedder | None" = None,
    ) -> None:
        # With `remote`, the vectors come from the hosted model. Chunks are still sized with the
        # local model's tokenizer (a safe, smaller limit), and `local` is the fallback that makes
        # the vectors when the hosted model cannot (it sends nothing out).
        self._remote = remote
        self.fallback = local if remote is not None else None
        self.model_name = remote.config.model if remote else model_name
        self._model: TextEmbedding | None
        if remote is not None and local is not None:
            self._model = None  # not loaded twice: the local one is shared
            self._counter = local._counter
        else:
            # Half the logical CPUs (about the physical cores): measured about 1.4x faster than
            # the default, which oversubscribes the machine, and more threads do not help.
            self._model = TextEmbedding(
                model_name, cache_dir=str(cache_dir), threads=max(1, (os.cpu_count() or 2) // 2)
            )
            # A copy that does not truncate, so lengths are real (the model's own tokenizer stops
            # counting at 512).
            self._counter = Tokenizer.from_str(self._model.model.tokenizer.to_str())
            self._counter.no_truncation()
            self._counter.no_padding()
        self._lock = threading.Lock()  # one ONNX session; keep calls one at a time

    def count(self, text: str) -> int:
        """Tokens the model will read, including its two special tokens."""
        return len(self._counter.encode(text).ids)

    def tail(self, text: str, tokens: int) -> str:
        """The last `tokens` tokens of `text`, cut at a word boundary."""
        encoded = self._counter.encode(text, add_special_tokens=False)
        if len(encoded.ids) <= tokens:
            return text
        start = encoded.offsets[-tokens][0]
        cut = text[start:]
        space = text.rfind(" ", 0, start)
        return text[space + 1 :] if space >= 0 and start - space <= 12 else cut

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        for text in texts:
            if self.count(text) > MAX_EMBED_TOKENS:
                raise TooLongError(f"Text of {self.count(text)} tokens would be cut off")
        vectors = self._remote.embed(texts) if self._remote else self._embed_here(texts)
        if vectors and len(vectors[0]) != EMBEDDING_DIM:
            raise RuntimeError(
                f"{self.model_name} gives {len(vectors[0])} dimensions; the database expects "
                f"{EMBEDDING_DIM}. Changing the embedding model needs a migration."
            )
        return vectors

    def embed_query(self, text: str) -> list[float]:
        if self._remote is not None:
            # a short budget: a question must not wait long for a provider that is down
            return self._remote.embed([text], budget=self._remote.config.query_budget)[0]
        assert self._model is not None
        with self._lock:
            return next(iter(self._model.query_embed(text))).tolist()

    def _embed_here(self, texts: Sequence[str]) -> list[list[float]]:
        assert self._model is not None
        with self._lock:
            return [vector.tolist() for vector in self._model.passage_embed(list(texts))]

    def embed_tagged(self, texts: Sequence[str]) -> tuple[list[list[float]], str]:
        """The vectors, and the name of the model that really made them: the local model, when the
        hosted one is down (the chunks are marked, and a re-embed moves them later)."""
        try:
            return self.embed(texts), self.model_name
        except RemoteEmbeddingError as exc:
            if self.fallback is None:
                raise
            logger.warning("Hosted embedding failed, using the local model: %s", exc)
            return self.fallback.embed(texts), self.fallback.model_name

    def query_vector(self, text: str) -> tuple[list[float], str]:
        """A question's vector and the model that made it, which says which chunks it may be
        compared with. Falls back to the local model like `embed_tagged`."""
        try:
            return self.embed_query(text), self.model_name
        except RemoteEmbeddingError as exc:
            if self.fallback is None:
                raise
            logger.warning("Hosted embedding failed for a question, using the local model: %s", exc)
            return self.fallback.embed_query(text), self.fallback.model_name


class Reranker:
    def __init__(self, model_name: str, cache_dir: Path) -> None:
        self._model = TextCrossEncoder(model_name, cache_dir=str(cache_dir))
        self._lock = threading.Lock()

    def score(self, query: str, passages: Sequence[str]) -> list[float]:
        if not passages:
            return []
        with self._lock:
            return [float(score) for score in self._model.rerank(query, list(passages))]


@lru_cache
def get_embedder(config: ModelConfig) -> Embedder:
    if config.remote is None:
        return Embedder(config.embedding_model, config.cache_dir)
    local = get_embedder(replace(config, remote=None))  # the fallback, and the tokenizer
    return Embedder(
        config.embedding_model, config.cache_dir, RemoteEmbeddings(config.remote), local
    )


@lru_cache
def get_reranker(config: ModelConfig) -> Reranker:
    return Reranker(config.rerank_model, config.cache_dir)
