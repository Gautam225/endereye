"""Each chunk records which embedding model made its vector. Search only compares like with like,
and a re-embed moves the rest over from the text already stored (needs the test database)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_example_checks import REVENUE, add_example, two_tables
from test_spaces import admin, api, data_dir, external, person  # noqa: F401

from app.core.config import Settings

OLD = "old/model-v1"


def tag_all(sql: Any, space_id: str, model: str) -> None:
    sql("UPDATE chunks SET embedding_model = :m WHERE space_id = :s", {"m": model, "s": space_id})


def models(sql: Any, space_id: str) -> set[str]:
    rows = sql("SELECT DISTINCT embedding_model FROM chunks WHERE space_id = :s", {"s": space_id})
    return {row[0] for row in rows}


def vectors(sql: Any, space_id: str) -> dict[int, list[float]]:
    rows = sql("SELECT id, embedding::text FROM chunks WHERE space_id = :s", {"s": space_id})
    return {row[0]: json.loads(row[1]) for row in rows}


def status(boss: Any, space_id: str) -> dict[str, Any]:
    response = boss.get(f"/spaces/{space_id}/index")
    assert response.status_code == 200, response.text
    return response.json()


def wait_until_moved(boss: Any, space_id: str, seconds: float = 120) -> None:
    deadline = time.monotonic() + seconds
    while status(boss, space_id)["stale_chunks"] and time.monotonic() < deadline:
        time.sleep(0.5)
    assert status(boss, space_id)["stale_chunks"] == 0, "the re-embed did not finish"


def test_new_chunks_are_tagged_with_the_model_that_made_them(
    api: TestClient, sql: Any, settings: Settings
) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)

    assert models(sql, space_id) == {settings.embedding_model}
    now = status(boss, space_id)
    assert now["embedding_model"] == settings.embedding_model
    assert (now["embedding_provider"], now["stale_chunks"]) == ("local", 0)


def test_chunks_from_another_model_are_counted_and_left_out_of_vector_search(
    api: TestClient, sql: Any
) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    add_example(boss, space_id, "Revenue by region?", REVENUE)
    total = len(vectors(sql, space_id))
    before = boss.get(f"/spaces/{space_id}/search", params={"q": "revenue by region"}).json()
    assert any(hit["vector_rank"] is not None for hit in before["hits"])

    tag_all(sql, space_id, OLD)

    assert status(boss, space_id)["stale_chunks"] == total
    after = boss.get(f"/spaces/{space_id}/search", params={"q": "revenue by region"}).json()
    assert all(hit["vector_rank"] is None for hit in after["hits"])  # never compared
    assert any(hit["bm25_rank"] is not None for hit in after["hits"])  # still found by its words


def test_reembedding_moves_every_chunk_and_search_recovers(api: TestClient, sql: Any) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    add_example(boss, space_id, "Revenue by region?", REVENUE)
    original = vectors(sql, space_id)
    tag_all(sql, space_id, OLD)

    started = boss.post(f"/spaces/{space_id}/index/reembed")

    assert started.status_code == 200, started.text
    assert started.json() == {"stale": len(original), "started": True}
    wait_until_moved(boss, space_id)
    after = vectors(sql, space_id)
    assert after.keys() == original.keys()
    for chunk_id, vector in original.items():  # made again from the stored text: the same vector
        assert after[chunk_id] == pytest.approx(vector, abs=1e-4)
    found = boss.get(f"/spaces/{space_id}/search", params={"q": "revenue by region"}).json()
    assert any(hit["vector_rank"] is not None for hit in found["hits"])


def test_there_is_nothing_to_do_when_every_chunk_is_current(api: TestClient) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)

    again = boss.post(f"/spaces/{space_id}/index/reembed")

    assert again.json() == {"stale": 0, "started": False}


def test_only_editors_can_start_a_reembed(api: TestClient) -> None:
    boss = admin(api)
    viewer = person(api, boss, "viewer@example.com", "viewer")
    space_id, _ = two_tables(boss)
    added = boss.put(f"/spaces/{space_id}/members/{viewer.id}", json={"role": "viewer"})
    assert added.status_code == 200, added.text

    assert viewer.post(f"/spaces/{space_id}/index/reembed").status_code == 403


def test_changing_an_item_re_embeds_its_old_vectors_with_the_current_model(
    api: TestClient, sql: Any, settings: Settings
) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    add_example(boss, space_id, "Revenue by region?", REVENUE)
    tag_all(sql, space_id, OLD)

    # Saving any item re-syncs the items: text that did not change is still re-embedded, because
    # its vector came from another model.
    saved = boss.post(
        f"/spaces/{space_id}/knowledge",
        json={"kind": "instruction", "title": "", "body": "Revenue means the amount column."},
    )

    assert saved.status_code == 201, saved.text
    item_models = sql(
        "SELECT DISTINCT embedding_model FROM chunks "
        "WHERE space_id = :s AND source_type IN ('example_sql', 'instruction')",
        {"s": space_id},
    )
    assert {row[0] for row in item_models} == {settings.embedding_model}
