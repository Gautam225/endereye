"""Vectors from a hosted embedding model on OpenRouter (the OpenAI-compatible /embeddings call).

Blocking, like the local model: call it from a worker thread. Texts are sent in batches, several
requests at once. Every request goes through the same key pool the chat uses: a rate-limited or
out-of-credit key rests while the next one is tried, and a rejected key is switched off.
"""

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx2
import openai

from app.llm.failures import DATA_POLICY, Failure, ProviderResponseError, classify
from app.llm.key_pool import ApiKey, KeyPool

logger = logging.getLogger(__name__)

MIN_ATTEMPTS = 4  # failed requests per batch before giving up (more when there are many keys)
MAX_WAIT_SECONDS = 120.0  # longest a batch waits, in all, for a resting key
MAX_SLEEP_SECONDS = 15.0  # one wait


class RemoteEmbeddingError(Exception):
    """The hosted model could not produce the vectors (the message is safe to show)."""


@dataclass(frozen=True, slots=True)
class RemoteConfig:
    base_url: str
    model: str
    api_keys: tuple[str, ...] = field(repr=False)
    dimensions: int  # the size the database stores; longer vectors are shortened to it
    batch_size: int = 32
    concurrency: int = 4
    timeout: float = 60.0
    query_budget: float = 8.0  # most seconds a chat question waits for its vector
    cooldown: float = 60.0  # how long a rate-limited key rests when the provider does not say
    app_name: str = "Eye of Ender"


def shorten(vector: Sequence[float], size: int) -> list[float]:
    """The first `size` numbers, scaled back to length 1. Models trained for this (Matryoshka
    models, which OpenRouter's NVIDIA and OpenAI embedders are) keep their meaning when cut."""
    if len(vector) == size:
        return [float(x) for x in vector]
    cut = [float(x) for x in vector[:size]]
    norm = math.sqrt(sum(x * x for x in cut))
    return [x / norm for x in cut] if norm else cut


class RemoteEmbeddings:
    def __init__(
        self,
        config: RemoteConfig,
        *,
        http_client: httpx2.Client | None = None,  # injected by tests
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._pool = KeyPool(
            list(config.api_keys), rate_limit_cooldown=config.cooldown, clock=clock
        )
        self._http_client = http_client
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()  # the pool and the clients are shared by the worker threads
        self._clients: dict[int, openai.OpenAI] = {}

    @property
    def configured(self) -> bool:
        return self._pool.configured

    def embed(self, texts: Sequence[str], budget: float | None = None) -> list[list[float]]:
        """Vectors for the texts. `budget` is the most seconds to spend in all (a chat question
        must not wait long for a provider that is down); without it, requests retry patiently."""
        if not texts:
            return []
        if not self._pool.configured:
            raise RemoteEmbeddingError(
                "No OpenRouter API key is configured, so the hosted embedding model cannot be used."
            )
        deadline = None if budget is None else self._clock() + budget
        size = self.config.batch_size
        batches = [list(texts[i : i + size]) for i in range(0, len(texts), size)]
        if len(batches) == 1:
            return self._embed_batch(batches[0], deadline)
        with ThreadPoolExecutor(min(self.config.concurrency, len(batches))) as pool:
            # map keeps the order, and raises the first failure
            parts = pool.map(lambda batch: self._embed_batch(batch, deadline), batches)
            return [vector for part in parts for vector in part]

    # ── one batch ─────────────────────────────────────────────────────────

    def _embed_batch(self, batch: list[str], deadline: float | None = None) -> list[list[float]]:
        model = self.config.model
        attempts_left = max(MIN_ATTEMPTS, 2 * len(self._pool.keys))
        waited = 0.0
        last: Failure | None = None
        while attempts_left > 0:
            remaining = None if deadline is None else deadline - self._clock()
            if remaining is not None and remaining <= 0:
                raise RemoteEmbeddingError("The hosted embedding model did not answer in time.")
            key = self._next_key()
            if key is None:
                wait = self._wait_for_key()
                if wait is None:
                    break  # every key is switched off
                if waited + wait > MAX_WAIT_SECONDS or (remaining is not None and wait > remaining):
                    break
                waited += wait
                self._sleep(wait)
                continue
            try:
                vectors = self._request(key, batch, remaining)
            except RemoteEmbeddingError:
                raise  # the model does not fit the database: another key or try would not help
            except Exception as exc:
                failure = classify(exc)
                last = failure
                with self._lock:
                    self._pool.record_failure(key, model, failure)
                if failure.is_request_problem or failure.outcome == DATA_POLICY:
                    raise RemoteEmbeddingError(self._explain(failure)) from exc
                logger.warning(
                    "embedding request failed (%s): %s", failure.outcome, failure.message
                )
                attempts_left -= 1
                continue
            with self._lock:
                self._pool.record_success(key, model)
            return vectors
        raise RemoteEmbeddingError(
            self._explain(last) if last else "No OpenRouter key is available right now."
        )

    def _request(
        self, key: ApiKey, batch: list[str], remaining: float | None = None
    ) -> list[list[float]]:
        client = self._client(key)
        if remaining is not None:  # never wait on one request longer than the budget has left
            client = client.with_options(timeout=min(self.config.timeout, remaining))
        response = client.embeddings.create(
            model=self.config.model, input=batch, encoding_format="float"
        )
        data = sorted(response.data, key=lambda item: item.index)
        if [item.index for item in data] != list(range(len(batch))):
            raise ProviderResponseError("The embedding service returned the wrong vectors.")
        vectors = []
        for item in data:
            if len(item.embedding) < self.config.dimensions:
                raise RemoteEmbeddingError(
                    f"{self.config.model} gives {len(item.embedding)} numbers per text; the "
                    f"database stores {self.config.dimensions}. Pick a model with at least that "
                    "many, or change the stored size (a migration)."
                )
            vectors.append(shorten(item.embedding, self.config.dimensions))
        return vectors

    # ── keys and clients ──────────────────────────────────────────────────

    def _next_key(self) -> ApiKey | None:
        with self._lock:
            for key in self._pool.rotation():
                if self._pool.is_available(key, self.config.model):
                    return key
        return None

    def _wait_for_key(self) -> float | None:
        with self._lock:
            wait = self._pool.seconds_until_available([self.config.model])
        return None if wait is None else min(max(wait, 0.5), MAX_SLEEP_SECONDS)

    def _client(self, key: ApiKey) -> openai.OpenAI:
        with self._lock:
            client = self._clients.get(key.index)
            if client is None:
                client = openai.OpenAI(
                    api_key=key.secret,
                    base_url=self.config.base_url,
                    max_retries=0,  # the key pool is the only retry logic
                    timeout=self.config.timeout,
                    default_headers={"X-Title": self.config.app_name},
                    http_client=self._http_client,
                )
                self._clients[key.index] = client
            return client

    @staticmethod
    def _explain(failure: Failure) -> str:
        return f"OpenRouter could not embed the text ({failure.outcome}): {failure.message}"
