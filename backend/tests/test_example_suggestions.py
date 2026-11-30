"""Example queries suggested by people who cannot edit, and reviewed by editors (needs the test
database): held back from the AI until approved, with the editors told and the suggester told."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_knowledge import customers_csv, sales_csv
from test_notifications import waiting
from test_spaces import admin, api, data_dir, external, new_space, person  # noqa: F401

REVENUE = "SELECT region, sum(amount) AS revenue FROM sales GROUP BY 1"
QUESTION = "What is the revenue by region?"


class Setup:
    def __init__(self, api: TestClient) -> None:
        self.boss = admin(api)
        self.editor = person(api, self.boss, "editor@example.com", "editor")
        self.viewer = person(api, self.boss, "viewer@example.com", "viewer")
        self.outsider = person(api, self.boss, "outsider@example.com", "viewer")
        self.space = new_space(self.boss)
        for name, content in (("sales", sales_csv()), ("customers", customers_csv())):
            assert self.boss.upload(self.space, f"{name}.csv", content).status_code == 201
        for who, role in ((self.editor, "editor"), (self.viewer, "viewer")):
            added = self.boss.put(f"/spaces/{self.space}/members/{who.id}", json={"role": role})
            assert added.status_code == 200, added.text

    def suggest(self, who: Any, sql: str = REVENUE, question: str = QUESTION) -> Any:
        return who.post(
            f"/spaces/{self.space}/knowledge/suggest", json={"title": question, "body": sql}
        )

    def waiting(self) -> list[dict[str, Any]]:
        listed = self.editor.get(f"/spaces/{self.space}/knowledge/suggestions")
        assert listed.status_code == 200, listed.text
        return listed.json()

    def searchable(self, sql: Any, item_id: str) -> int:
        [row] = sql("SELECT count(*) FROM chunks WHERE source_key = :k", {"k": f"item:{item_id}"})
        return row[0]


@pytest.fixture
def setup(api: TestClient) -> Setup:
    return Setup(api)


def test_a_viewer_can_suggest_an_example_and_it_waits(setup: Setup, sql: Any) -> None:
    made = setup.suggest(setup.viewer)

    assert made.status_code == 201, made.text
    item = made.json()
    assert (item["status"], item["trusted"], item["kind"]) == ("suggested", False, "example_sql")
    assert setup.searchable(sql, item["id"]) == 0  # the AI is not shown it
    everything = setup.boss.get(f"/spaces/{setup.space}/knowledge").json()
    assert item["id"] not in [i["id"] for i in everything]  # not in the list of examples
    [waiting_one] = setup.waiting()
    assert waiting_one["id"] == item["id"] and waiting_one["suggested_by"] == "viewer"


def test_only_editors_see_and_review_the_queue(setup: Setup) -> None:
    item = setup.suggest(setup.viewer).json()
    base = f"/spaces/{setup.space}/knowledge"

    for attempt in (
        setup.viewer.get(f"{base}/suggestions"),
        setup.viewer.get(f"{base}/{item['id']}/preview"),
        setup.viewer.post(f"{base}/{item['id']}/approve", json={}),
        setup.viewer.post(f"{base}/{item['id']}/reject", json={"reason": "no"}),
    ):
        assert attempt.status_code == 403, attempt.text
    assert (
        setup.outsider.post(f"{base}/suggest", json={"title": "q", "body": REVENUE}).status_code
        == 404
    )


def test_a_suggestion_must_run_and_must_not_repeat_an_example(setup: Setup) -> None:
    broken = setup.suggest(setup.viewer, "SELECT nothing FROM nowhere")
    assert broken.status_code == 400 and "nowhere" in broken.json()["error"]["message"]
    no_column = setup.suggest(setup.viewer, "SELECT missing_column FROM sales")
    assert no_column.status_code == 400 and "does not run" in no_column.json()["error"]["message"]

    assert setup.suggest(setup.viewer).status_code == 201
    again = setup.suggest(
        setup.viewer, "select region, SUM(amount) as revenue from sales group by 1;"
    )
    assert (again.status_code, again.json()["error"]["code"]) == (409, "duplicate_example")

    saved = setup.editor.post(
        f"/spaces/{setup.space}/knowledge",
        json={
            "kind": "example_sql",
            "title": "Customers",
            "body": "SELECT count(*) FROM customers",
        },
    )
    assert saved.status_code == 201
    repeat = setup.suggest(setup.viewer, "SELECT count(*) FROM customers")
    assert repeat.status_code == 409  # already an (approved) example


def test_the_editors_are_told_but_not_the_person_who_suggested(setup: Setup) -> None:
    setup.suggest(setup.viewer)

    told = [n for n in waiting(setup.editor) if n["kind"] == "example_suggested"]

    assert len(told) == 1 and QUESTION in told[0]["body"]
    assert "viewer" in told[0]["title"] and told[0]["link"].endswith("?tab=knowledge")
    assert [n for n in waiting(setup.viewer) if n["kind"] == "example_suggested"] == []


def test_approving_makes_it_an_ordinary_example_and_tells_the_suggester(
    setup: Setup, sql: Any
) -> None:
    item = setup.suggest(setup.viewer).json()
    base = f"/spaces/{setup.space}/knowledge/{item['id']}"

    approved = setup.editor.post(
        f"{base}/approve",
        json={"title": "Revenue per region", "note": "Use for sales totals", "trusted": True},
    )

    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert (body["status"], body["trusted"], body["title"]) == (
        "active",
        True,
        "Revenue per region",
    )
    assert setup.searchable(sql, item["id"]) > 0  # now the AI is shown it
    assert item["id"] in [
        i["id"] for i in setup.boss.get(f"/spaces/{setup.space}/knowledge").json()
    ]
    assert setup.waiting() == []
    told = [n for n in waiting(setup.viewer) if n["kind"] == "example_reviewed"]
    assert len(told) == 1 and "approved" in told[0]["title"]
    assert setup.editor.post(f"{base}/approve", json={}).status_code == 404  # already reviewed


def test_an_edited_suggestion_that_no_longer_runs_is_not_approved(setup: Setup) -> None:
    item = setup.suggest(setup.viewer).json()

    refused = setup.editor.post(
        f"/spaces/{setup.space}/knowledge/{item['id']}/approve",
        json={"body": "SELECT missing_column FROM sales"},
    )

    assert refused.status_code == 400
    assert [i["id"] for i in setup.waiting()] == [item["id"]]  # still waiting


def test_rejecting_removes_it_and_tells_the_suggester_why(setup: Setup, sql: Any) -> None:
    item = setup.suggest(setup.viewer).json()
    base = f"/spaces/{setup.space}/knowledge/{item['id']}"

    assert setup.editor.post(f"{base}/reject", json={}).status_code == 422  # a reason is needed
    rejected = setup.editor.post(
        f"{base}/reject", json={"reason": "We already track this in a dashboard"}
    )

    assert rejected.status_code == 204
    assert setup.waiting() == []
    told = [n for n in waiting(setup.viewer) if n["kind"] == "example_reviewed"]
    assert len(told) == 1 and "dashboard" in told[0]["body"]
    assert setup.searchable(sql, item["id"]) == 0


def test_an_editor_can_preview_the_rows_a_suggestion_gives(setup: Setup) -> None:
    item = setup.suggest(setup.viewer).json()

    preview = setup.editor.get(f"/spaces/{setup.space}/knowledge/{item['id']}/preview")

    assert preview.status_code == 200, preview.text
    shown = preview.json()
    assert [c["name"] for c in shown["columns"]] == ["region", "revenue"]
    assert 0 < len(shown["rows"]) <= 10  # run now for this editor, not stored with the suggestion


def test_a_preview_is_only_for_suggestions_that_are_still_waiting(setup: Setup) -> None:
    item = setup.suggest(setup.viewer).json()
    setup.editor.post(f"/spaces/{setup.space}/knowledge/{item['id']}/approve", json={})

    gone = setup.editor.get(f"/spaces/{setup.space}/knowledge/{item['id']}/preview")

    assert gone.status_code == 404
