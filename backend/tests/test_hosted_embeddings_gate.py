"""Which spaces may use a hosted embedding model: not the ones built on a database whose owner
keeps its results from the AI service (needs the test server)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

import pytest
from fastapi.testclient import TestClient
from test_connections import ExternalServer, conn_api, server  # noqa: F401
from test_external_queries import data, warehouse  # noqa: F401
from test_external_tables import objects  # noqa: F401
from test_knowledge import sales_csv
from test_spaces import admin, data_dir, new_space  # noqa: F401

pytestmark = pytest.mark.db


def hosted(boss, space_id: str) -> bool:  # type: ignore[no-untyped-def]
    response = boss.get(f"/spaces/{space_id}/index")
    assert response.status_code == 200, response.text
    return response.json()["hosted_embeddings"]


def test_a_space_of_uploaded_files_may_use_the_hosted_model(conn_api: TestClient) -> None:
    boss = admin(conn_api)
    space_id = new_space(boss)
    assert boss.upload(space_id, "sales.csv", sales_csv()).status_code == 201

    assert hosted(boss, space_id) is True


def test_a_space_on_a_database_that_keeps_its_results_in_stays_local(
    conn_api: TestClient, server: ExternalServer
) -> None:
    boss = admin(conn_api)
    space_id, cid = warehouse(boss, server)

    assert hosted(boss, space_id) is False  # the default: results are not shared with the AI

    allowed = boss.patch(f"/connections/{cid}", json={"share_results_with_ai": True})
    assert allowed.status_code == 200, allowed.text
    assert hosted(boss, space_id) is True  # its owner allowed it

    kept = boss.patch(f"/connections/{cid}", json={"share_results_with_ai": False})
    assert kept.status_code == 200, kept.text
    assert hosted(boss, space_id) is False
