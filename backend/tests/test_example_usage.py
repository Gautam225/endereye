"""How often each example query is shown to the AI and run as the answer (needs the test
database)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

import asyncio
import uuid
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from test_example_checks import CUSTOMERS, REVENUE, add_example, example, two_tables
from test_spaces import admin, api, data_dir, external  # noqa: F401

from app.core.config import Settings
from app.services import knowledge


def record(settings: Settings, space_id: str, shown: list[str], ran: str) -> None:
    async def run() -> None:
        engine = create_async_engine(settings.sqlalchemy_url)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await knowledge.record_example_use(session, uuid.UUID(space_id), shown, ran)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_a_new_example_starts_unused(api: TestClient) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)

    saved = add_example(boss, space_id, "Revenue by region?", REVENUE)

    assert (saved["shown_count"], saved["used_count"], saved["last_used_at"]) == (0, 0, None)


def test_shown_examples_are_counted_and_the_one_that_ran_is_marked_used(
    api: TestClient, settings: Settings
) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    revenue = add_example(boss, space_id, "Revenue by region?", REVENUE)
    customers = add_example(boss, space_id, "How many customers?", CUSTOMERS)

    # The AI saw both; the answer ran the revenue one, written with other case and spacing.
    record(settings, space_id, [REVENUE, CUSTOMERS], REVENUE.lower().replace(" ", "  ") + ";")

    used = example(boss, space_id, revenue["id"])
    assert (used["shown_count"], used["used_count"]) == (1, 1) and used["last_used_at"]
    only_shown = example(boss, space_id, customers["id"])
    assert (only_shown["shown_count"], only_shown["used_count"]) == (1, 0)
    assert only_shown["last_used_at"] is None


def test_counts_add_up_and_unmatched_sql_counts_nothing(
    api: TestClient, settings: Settings
) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    revenue = add_example(boss, space_id, "Revenue by region?", REVENUE)

    record(settings, space_id, [REVENUE], REVENUE)
    record(settings, space_id, [REVENUE], "SELECT 1")
    record(settings, space_id, [], REVENUE)  # nothing was shown: nothing to count
    record(settings, space_id, ["SELECT * FROM somewhere_else"], REVENUE)

    counted: Any = example(boss, space_id, revenue["id"])
    assert (counted["shown_count"], counted["used_count"]) == (2, 1)


def test_a_waiting_suggestion_is_not_counted(api: TestClient, settings: Settings) -> None:
    boss = admin(api)
    space_id, _ = two_tables(boss)
    made = boss.post(
        f"/spaces/{space_id}/knowledge/suggest", json={"title": "Revenue?", "body": REVENUE}
    )
    assert made.status_code == 201, made.text

    record(settings, space_id, [REVENUE], REVENUE)

    waiting = boss.get(f"/spaces/{space_id}/knowledge/suggestions").json()
    assert (waiting[0]["shown_count"], waiting[0]["used_count"]) == (0, 0)
