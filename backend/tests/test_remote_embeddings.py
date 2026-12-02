"""Vectors from a hosted model on OpenRouter, against a fake one (no network, no real keys):
batching, order, shortening to the stored size, key rotation, resting and the errors."""

import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest

from app.core.config import load_settings
from app.rag.models import Embedder
from app.rag.remote import RemoteConfig, RemoteEmbeddingError, RemoteEmbeddings, shorten
from app.services.indexing import model_config

KEYS = tuple(f"sk-or-test-key-{n}-0000000000" for n in range(1, 4))
DIMS = 4


def vector_for(text: str, size: int = 6) -> list[float]:
    """A made-up vector that depends on the text, so a wrong order is noticed."""
    return [float(len(text) + n) for n in range(size)]


class Fake:
    """Stands in for OpenRouter. Records every request; `respond` may override the answer."""

    def __init__(
        self,
        respond: Callable[[dict[str, Any]], httpx2.Response | None] | None = None,
        size: int = 6,
    ) -> None:
        self.respond = respond
        self.size = size
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        match = re.search(r"key-(\d+)", request.headers.get("authorization", ""))
        call = {
            "key": int(match.group(1)) if match else None,
            "body": body,
            "n": len(self.requests),
        }
        self.requests.append(call)
        answer = self.respond(call) if self.respond else None
        if answer is not None:
            return answer
        texts = body["input"]
        data = [
            {"object": "embedding", "index": i, "embedding": vector_for(t, self.size)}
            for i, t in enumerate(texts)
        ]
        data.reverse()  # out of order on purpose: the client must sort by index
        return httpx2.Response(
            200, json={"object": "list", "data": data, "model": body["model"], "usage": {}}
        )


def error(status: int, message: str = "nope", headers: dict[str, str] | None = None):
    return httpx2.Response(status, json={"error": {"message": message}}, headers=headers or {})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make(
    fake: Fake,
    *,
    keys: tuple[str, ...] = KEYS,
    clock: Clock | None = None,
    dimensions: int = DIMS,
    **overrides: Any,
) -> RemoteEmbeddings:
    clock = clock or Clock()
    config = RemoteConfig(
        base_url="https://openrouter.test/api/v1",
        model="nvidia/test-embed",
        api_keys=keys,
        dimensions=dimensions,
        **overrides,
    )
    return RemoteEmbeddings(
        config,
        http_client=httpx2.Client(transport=httpx2.MockTransport(fake)),
        clock=clock,
        sleep=clock.sleep,
    )


# ── shortening ────────────────────────────────────────────────────────────────


def test_a_vector_of_the_right_size_is_left_alone() -> None:
    assert shorten([3.0, 4.0], 2) == [3.0, 4.0]


def test_a_longer_vector_is_cut_and_scaled_back_to_length_one() -> None:
    cut = shorten([3.0, 4.0, 9.0, 9.0], 2)

    assert cut == pytest.approx([0.6, 0.8])
    assert math.sqrt(sum(x * x for x in cut)) == pytest.approx(1.0)
    assert shorten([0.0, 0.0, 5.0], 2) == [0.0, 0.0]  # nothing to scale


# ── batching ──────────────────────────────────────────────────────────────────


def test_texts_are_sent_in_batches_and_come_back_in_order() -> None:
    fake = Fake()
    texts = ["x" * n for n in range(1, 71)]  # 70 texts, all different lengths

    vectors = make(fake, batch_size=32, concurrency=3).embed(texts)

    assert sorted(len(call["body"]["input"]) for call in fake.requests) == [6, 32, 32]
    assert len(vectors) == 70
    for text, vector in zip(texts, vectors, strict=True):
        assert vector == pytest.approx(shorten(vector_for(text), DIMS))  # the right text's vector
        assert len(vector) == DIMS


def test_the_request_names_the_model_and_asks_for_plain_numbers() -> None:
    fake = Fake()

    make(fake).embed(["hello"])

    [call] = fake.requests
    assert call["body"]["model"] == "nvidia/test-embed"
    assert call["body"]["input"] == ["hello"]
    assert call["body"]["encoding_format"] == "float"


def test_no_texts_means_no_requests() -> None:
    fake = Fake()

    assert make(fake).embed([]) == []
    assert fake.requests == []


# ── keys, resting, failures ───────────────────────────────────────────────────


def test_a_rate_limited_key_rests_and_the_next_key_is_used() -> None:
    fake = Fake(
        lambda call: error(429, "slow down", {"retry-after": "30"}) if call["n"] == 0 else None
    )
    remote = make(fake)

    first = remote.embed(["a"])
    second = remote.embed(["b"])

    assert len(first) == len(second) == 1
    limited = fake.requests[0]["key"]
    assert fake.requests[1]["key"] != limited  # the retry went to another key
    assert all(call["key"] != limited for call in fake.requests[2:])  # and it is resting


def test_a_rejected_key_is_switched_off_for_good() -> None:
    fake = Fake(lambda call: error(401, "bad key") if call["key"] == 1 else None)
    remote = make(fake)

    for _ in range(4):
        assert len(remote.embed(["a"])) == 1

    assert sum(call["key"] == 1 for call in fake.requests) == 1  # tried once, never again


def test_a_server_error_is_retried() -> None:
    fake = Fake(lambda call: error(500, "oops") if call["n"] < 2 else None)

    vectors = make(fake).embed(["a"])

    assert len(vectors) == 1 and len(fake.requests) == 3


def test_a_bad_request_stops_at_once_without_trying_every_key() -> None:
    fake = Fake(lambda call: error(400, "input too long"))

    with pytest.raises(RemoteEmbeddingError, match="input too long"):
        make(fake).embed(["a"])

    assert len(fake.requests) == 1


def test_when_every_key_is_rejected_it_says_so() -> None:
    fake = Fake(lambda call: error(401, "bad key"))

    with pytest.raises(RemoteEmbeddingError, match="invalid_key"):
        make(fake).embed(["a"])

    assert len(fake.requests) == len(KEYS)


def test_a_single_rate_limited_key_is_waited_for_not_hammered() -> None:
    clock = Clock()
    fake = Fake(lambda call: error(429, "slow", {"retry-after": "5"}) if call["n"] == 0 else None)

    vectors = make(fake, keys=KEYS[:1], clock=clock).embed(["a"])

    assert len(vectors) == 1 and len(fake.requests) == 2
    assert clock.slept == [pytest.approx(5.0)]


def test_a_wrong_number_of_vectors_is_not_accepted() -> None:
    def short(call: dict[str, Any]) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1.0] * 6}], "model": "m", "usage": {}},
        )

    with pytest.raises(RemoteEmbeddingError, match="server_error"):
        make(Fake(short)).embed(["a", "b"])


def test_a_model_with_too_few_numbers_is_refused_with_a_clear_message() -> None:
    fake = Fake(size=3)  # the database stores 4

    with pytest.raises(RemoteEmbeddingError, match="gives 3 numbers per text"):
        make(fake).embed(["a"])

    assert len(fake.requests) == 1


def test_without_a_key_it_says_what_to_configure() -> None:
    with pytest.raises(RemoteEmbeddingError, match="No OpenRouter API key"):
        make(Fake(), keys=()).embed(["a"])


# ── the setting ───────────────────────────────────────────────────────────────


def settings_with(**overrides: Any):
    return load_settings(
        _env_file=None,
        postgres_password="unused",
        secret_key="test-secret-" + "x" * 32,
        openrouter_api_keys=list(KEYS),
        **overrides,
    )


def test_the_default_is_the_local_model() -> None:
    settings = settings_with()

    assert settings.embedding_provider == "local"
    assert model_config(settings).remote is None


def test_choosing_openrouter_builds_the_hosted_config() -> None:
    settings = settings_with(embedding_provider="openrouter", embedding_batch_size=16)

    remote = model_config(settings).remote

    assert remote is not None
    assert (remote.model, remote.batch_size, remote.dimensions) == (
        "nvidia/nemotron-3.5-embed-1b:free",
        16,
        384,
    )
    assert remote.api_keys == KEYS
    assert KEYS[0] not in repr(remote)  # keys never show up in logs


def test_the_embedder_uses_the_hosted_model_when_given_one(settings: Any) -> None:
    fake = Fake(size=384)
    remote = make(fake)
    remote.config = RemoteConfig(
        base_url=remote.config.base_url, model="nvidia/test-embed", api_keys=KEYS, dimensions=384
    )
    embedder = Embedder(settings.embedding_model, Path(settings.models_dir), remote)

    vectors = embedder.embed(["revenue by region"])
    query = embedder.embed_query("revenue by region")

    assert embedder.model_name == "nvidia/test-embed"
    assert len(vectors) == 1 and len(vectors[0]) == 384 and len(query) == 384
    assert len(fake.requests) == 2  # nothing was embedded on this machine
    assert embedder.count("revenue by region") > 0  # chunks are still sized locally


# ── the hosted model with the local one behind it ─────────────────────────────


def with_fallback(
    settings: Any, fake: Fake, *, keys: tuple[str, ...] = KEYS, clock: Clock | None = None
) -> Embedder:
    local = Embedder(settings.embedding_model, Path(settings.models_dir))
    remote = make(fake, keys=keys, clock=clock, dimensions=384)
    return Embedder(settings.embedding_model, Path(settings.models_dir), remote, local)


def test_when_the_hosted_model_works_the_vectors_and_the_questions_come_from_it(
    settings: Any,
) -> None:
    fake = Fake(size=384)
    embedder = with_fallback(settings, fake)

    vectors, made_by = embedder.embed_tagged(["revenue by region"])
    question, asked_by = embedder.query_vector("revenue by region")

    assert made_by == asked_by == "nvidia/test-embed"
    assert len(vectors[0]) == len(question) == 384
    assert len(fake.requests) == 2
    assert embedder._model is None  # the local model is not loaded twice, only shared


def test_when_every_key_is_rejected_the_local_model_makes_the_vectors(settings: Any) -> None:
    embedder = with_fallback(settings, Fake(lambda call: error(401, "bad key"), size=384))

    vectors, made_by = embedder.embed_tagged(["revenue by region"])
    question, asked_by = embedder.query_vector("revenue by region")

    assert made_by == asked_by == settings.embedding_model  # marked, so search compares like
    assert len(vectors[0]) == len(question) == 384


def test_a_question_does_not_wait_for_a_rate_limited_provider(settings: Any) -> None:
    clock = Clock()
    fake = Fake(lambda call: error(429, "slow", {"retry-after": "60"}), size=384)
    embedder = with_fallback(settings, fake, keys=KEYS[:1], clock=clock)

    _, asked_by = embedder.query_vector("revenue by region")

    assert asked_by == settings.embedding_model  # answered by the local model at once
    assert clock.slept == []  # no waiting for the key to rest
    assert len(fake.requests) == 1


def test_without_a_local_model_behind_it_the_error_is_raised(settings: Any) -> None:
    remote = make(Fake(lambda call: error(401, "bad key"), size=384), dimensions=384)
    embedder = Embedder(settings.embedding_model, Path(settings.models_dir), remote)

    with pytest.raises(RemoteEmbeddingError, match="invalid_key"):
        embedder.embed_tagged(["a"])
