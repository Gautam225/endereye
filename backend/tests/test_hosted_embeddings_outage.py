"""A hosted embedding model that goes down must not break uploads, search or chat: the local model
takes over, the chunks it makes are marked, and a re-embed moves them when the hosted one is back
(needs the test database; the hosted model is replaced by a stand-in)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_example_checks import two_tables
from test_spaces import admin, data_dir, external  # noqa: F401

from app.core.config import Settings
from app.main import create_app
from app.rag.remote import RemoteEmbeddingError, RemoteEmbeddings

HOSTED = "nvidia/nemotron-3.5-embed-1b:free"


@pytest.fixture
def hosted_api(
    settings: Settings, clean_db: None, data_dir: Path, external: Path
) -> Iterator[TestClient]:
    custom = settings.model_copy(
        update={
            "data_dir": data_dir,
            "local_data_roots": [str(external)],
            "max_upload_mb": 1,
            "embedding_provider": "openrouter",
            "openrouter_embedding_model": HOSTED,
        }
    )
    with TestClient(create_app(custom)) as client:
        yield client


def go_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(self: RemoteEmbeddings, texts: Any, budget: float | None = None) -> Any:
        raise RemoteEmbeddingError("The hosted model is down.")

    monkeypatch.setattr(RemoteEmbeddings, "embed", down)


def come_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def up(self: RemoteEmbeddings, texts: Any, budget: float | None = None) -> Any:
        return [[1.0] + [0.0] * 383 for _ in texts]

    monkeypatch.setattr(RemoteEmbeddings, "embed", up)


def status(boss: Any, space_id: str) -> dict[str, Any]:
    response = boss.get(f"/spaces/{space_id}/index")
    assert response.status_code == 200, response.text
    return response.json()


def tags(sql: Any, space_id: str) -> set[str]:
    rows = sql("SELECT DISTINCT embedding_model FROM chunks WHERE space_id = :s", {"s": space_id})
    return {row[0] for row in rows}


def test_uploads_and_search_still_work_while_the_hosted_model_is_down(
    hosted_api: TestClient, sql: Any, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_down(monkeypatch)
    boss = admin(hosted_api)

    space_id, _ = two_tables(boss)  # uploading two files must not fail

    now = status(boss, space_id)
    assert (now["embedding_provider"], now["embedding_model"]) == ("openrouter", HOSTED)
    assert tags(sql, space_id) == {settings.embedding_model}  # the local model made them
    assert now["stale_chunks"] > 0  # and they wait to be moved
    found = boss.get(f"/spaces/{space_id}/search", params={"q": "sales amount"}).json()
    assert found["hits"] and any(hit["vector_rank"] is not None for hit in found["hits"])


def test_a_reembed_pauses_while_the_hosted_model_is_down_and_finishes_when_it_is_back(
    hosted_api: TestClient, sql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_down(monkeypatch)
    boss = admin(hosted_api)
    space_id, _ = two_tables(boss)
    waiting = status(boss, space_id)["stale_chunks"]

    first = boss.post(f"/spaces/{space_id}/index/reembed")
    time.sleep(3)  # long enough to run, and to stop without looping

    assert first.json() == {"stale": waiting, "started": True}
    assert status(boss, space_id)["stale_chunks"] == waiting  # nothing was moved
    assert boss.post(f"/spaces/{space_id}/index/reembed").json()["started"] is True  # not stuck
    time.sleep(3)  # let that one pause too, before the provider comes back

    come_back(monkeypatch)
    again = boss.post(f"/spaces/{space_id}/index/reembed")
    assert again.json() == {"stale": waiting, "started": True}
    deadline = time.monotonic() + 60
    while status(boss, space_id)["stale_chunks"] and time.monotonic() < deadline:
        time.sleep(0.5)

    assert status(boss, space_id)["stale_chunks"] == 0
    assert tags(sql, space_id) == {HOSTED}
