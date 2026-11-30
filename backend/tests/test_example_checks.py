"""Example queries are run again when the tables change: one that no longer runs is marked and
left out of what the AI is shown, and comes back when it runs again (needs the test database)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

from typing import Any

from fastapi.testclient import TestClient
from test_knowledge import customers_csv, sales_csv
from test_spaces import admin, api, data_dir, external, new_space  # noqa: F401

REVENUE = "SELECT region, sum(amount) AS revenue FROM sales GROUP BY 1"
CUSTOMERS = "SELECT count(*) AS n FROM customers"


def add_example(boss: Any, space_id: str, question: str, sql: str) -> dict[str, Any]:
    response = boss.post(
        f"/spaces/{space_id}/knowledge",
        json={"kind": "example_sql", "title": question, "body": sql, "trusted": True},
    )
    assert response.status_code == 201, response.text
    return response.json()


def example(boss: Any, space_id: str, item_id: str) -> dict[str, Any]:
    listed = boss.get(f"/spaces/{space_id}/knowledge").json()
    return next(item for item in listed if item["id"] == item_id)


def searchable(sql: Any, item_id: str) -> int:
    [row] = sql("SELECT count(*) FROM chunks WHERE source_key = :k", {"k": f"item:{item_id}"})
    return row[0]


def two_tables(boss: Any) -> tuple[str, dict[str, str]]:
    space_id = new_space(boss)
    ids = {}
    for name, content in (("sales", sales_csv()), ("customers", customers_csv())):
        uploaded = boss.upload(space_id, f"{name}.csv", content)
        assert uploaded.status_code == 201, uploaded.text
        ids[name] = uploaded.json()["id"]
    return space_id, ids


def test_a_new_example_is_checked_when_it_is_saved(api: TestClient, sql: Any) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)

    saved = add_example(boss, space_id, "Revenue by region?", REVENUE)

    assert saved["check_error"] is None and saved["checked_at"] is not None
    assert searchable(sql, saved["id"]) > 0


def test_removing_a_table_marks_its_examples_and_hides_them_from_the_ai(
    api: TestClient, sql: Any
) -> None:
    boss = admin(api)
    space_id, tables = two_tables(boss)
    revenue = add_example(boss, space_id, "Revenue by region?", REVENUE)
    customers = add_example(boss, space_id, "How many customers?", CUSTOMERS)

    assert boss.delete(f"/spaces/{space_id}/tables/{tables['sales']}").status_code == 204

    broken = example(boss, space_id, revenue["id"])
    assert broken["check_error"] and "sales" in broken["check_error"].lower()
    assert searchable(sql, revenue["id"]) == 0  # no longer taught to the AI
    healthy = example(boss, space_id, customers["id"])  # the other table is still there
    assert healthy["check_error"] is None and searchable(sql, customers["id"]) > 0


def test_adding_the_table_back_puts_the_example_back(api: TestClient, sql: Any) -> None:
    boss = admin(api)
    space_id, tables = two_tables(boss)
    revenue = add_example(boss, space_id, "Revenue by region?", REVENUE)
    boss.delete(f"/spaces/{space_id}/tables/{tables['sales']}")
    assert example(boss, space_id, revenue["id"])["check_error"]

    assert boss.upload(space_id, "sales.csv", sales_csv()).status_code == 201

    fixed = example(boss, space_id, revenue["id"])
    assert fixed["check_error"] is None
    assert searchable(sql, revenue["id"]) > 0


def test_checking_again_by_hand_counts_the_examples_and_the_broken(api: TestClient) -> None:
    boss = admin(api)
    space_id, tables = two_tables(boss)
    add_example(boss, space_id, "Revenue by region?", REVENUE)
    add_example(boss, space_id, "How many customers?", CUSTOMERS)
    boss.delete(f"/spaces/{space_id}/tables/{tables['customers']}")

    again = boss.post(f"/spaces/{space_id}/knowledge/recheck")

    assert again.status_code == 200
    assert again.json() == {"checked": 2, "broken": 1}


def test_only_editors_can_ask_for_a_new_check(api: TestClient) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    from test_spaces import person

    viewer = person(api, boss, "viewer@example.com", "viewer")

    assert viewer.post(f"/spaces/{space_id}/knowledge/recheck").status_code in (403, 404)


def test_editing_a_broken_example_so_it_runs_again_clears_the_mark(
    api: TestClient, sql: Any
) -> None:
    boss = admin(api)
    space_id, tables = two_tables(boss)
    revenue = add_example(boss, space_id, "Revenue by region?", REVENUE)
    boss.delete(f"/spaces/{space_id}/tables/{tables['sales']}")
    assert example(boss, space_id, revenue["id"])["check_error"]

    # Point it at the table that is still there: it runs, so the mark goes.
    fixed = boss.patch(f"/spaces/{space_id}/knowledge/{revenue['id']}", json={"body": CUSTOMERS})

    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["check_error"] is None
    assert searchable(sql, revenue["id"]) > 0
