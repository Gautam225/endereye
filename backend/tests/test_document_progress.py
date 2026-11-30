"""The progress shown while a document is read: counted by the reader, saved on the document, and
cleared when the reading ends (needs the test database for most of it)."""

# The fixtures imported from other test files are used by name, which ruff reads as redefinitions.
# ruff: noqa: F811

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_citations import make_pdf
from test_ocr import SCANNED, TYPED, pdf_of, stored
from test_spaces import admin, api, data_dir, external, new_space  # noqa: F401

from app.db.models import Document
from app.rag import parsing
from app.rag.ocr import OcrOptions
from app.rag.parsing import Progress, read_document
from app.services import indexing

NOTE = b"# Handbook\n\nRefunds are paid within 14 days of the return."


def wait_until_read(who: Any, space_id: str) -> dict[str, Any]:
    for _ in range(400):
        listed = who.get(f"/spaces/{space_id}/documents").json()
        if listed[0]["status"] != "processing":
            return listed[0]
        time.sleep(0.05)
    raise AssertionError("the document was never read")


# ── Counting ─────────────────────────────────────────────────────────────────


def test_reading_a_short_pdf_counts_its_pages(tmp_path: Path) -> None:
    path = tmp_path / "short.pdf"
    path.write_bytes(make_pdf(["One.", "Two.", "Three."]))
    progress = Progress()

    read_document(path, options=OcrOptions(enabled=False), progress=progress)

    assert progress.snapshot()[:3] == ("reading", 3, 3)


def test_pages_read_by_several_processes_are_counted_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "long.pdf"
    path.write_bytes(make_pdf([f"Page {n} text." for n in range(1, 11)]))
    monkeypatch.setattr(parsing, "PARALLEL_MIN_PAGES", 1)
    monkeypatch.setattr(parsing, "PARSE_WORKERS", 2)
    progress = Progress()

    parsing._scan_pdf(path, progress)

    assert progress.snapshot()[:3] == ("reading", 10, 10)


def test_pages_that_need_ocr_are_counted_as_their_own_stage(tmp_path: Path) -> None:
    path = stored(tmp_path, pdf_of((TYPED, None), (None, SCANNED), (None, SCANNED)))
    progress = Progress()

    read_document(path, options=OcrOptions(True, 10), progress=progress)

    assert progress.snapshot()[:3] == ("pictures", 2, 2)  # the typed page needed none


def test_a_page_limit_caps_how_many_pictures_are_counted(tmp_path: Path) -> None:
    path = stored(tmp_path, pdf_of((None, SCANNED), (None, SCANNED), (None, SCANNED)))
    progress = Progress()

    read_document(path, options=OcrOptions(True, 2), progress=progress)

    assert progress.snapshot()[:3] == ("pictures", 2, 2)


# ── The time left ────────────────────────────────────────────────────────────


def processing(done: int, seconds_ago: int, status: str = "processing") -> Document:
    return Document(
        status=status,
        progress_stage="reading",
        progress_done=done,
        progress_total=500,
        progress_started_at=datetime.now(UTC) - timedelta(seconds=seconds_ago),
    )


def test_the_time_left_comes_from_the_pace_so_far() -> None:
    shown = processing(done=100, seconds_ago=60).progress

    assert shown is not None
    assert (shown["stage"], shown["done"], shown["total"]) == ("reading", 100, 500)
    assert 238 <= shown["seconds_left"] <= 245  # 60 s for 100 pages: about 240 s for the other 400


def test_no_time_is_guessed_from_the_first_few_pages() -> None:
    shown = processing(done=10, seconds_ago=30).progress  # under a twentieth of 500

    assert shown is not None and shown["seconds_left"] is None
    assert processing(done=0, seconds_ago=30).progress["seconds_left"] is None  # type: ignore[index]


def test_progress_is_only_shown_while_a_document_is_processing() -> None:
    assert processing(done=100, seconds_ago=60, status="ready").progress is None
    assert Document(status="processing").progress is None  # not started yet


# ── Saved on the document ────────────────────────────────────────────────────


def test_progress_is_saved_on_the_document_while_it_is_read(
    settings: Any, api: TestClient, sql: Any
) -> None:
    from app.db.session import create_engine

    boss = admin(api)
    space_id = new_space(boss)
    document = boss.post(f"/spaces/{space_id}/documents", files={"file": ("a.md", NOTE)}).json()
    wait_until_read(boss, space_id)
    sql("UPDATE documents SET status = 'processing' WHERE id = :i", {"i": document["id"]})
    progress = Progress()
    progress.begin("reading", 10, per_item=2)
    for _ in range(8):  # four pages, two steps each
        progress.step()

    async def save_for_a_moment() -> None:
        engine = create_engine(settings)
        try:
            task = asyncio.create_task(
                indexing._publish_progress(engine, uuid.UUID(document["id"]), progress, 0.05)
            )
            await asyncio.sleep(0.4)
            await indexing._stop_publishing(task)
        finally:
            await engine.dispose()

    asyncio.run(save_for_a_moment())

    shown = boss.get(f"/spaces/{space_id}/documents").json()[0]["progress"]
    assert (shown["stage"], shown["done"], shown["total"]) == ("reading", 4, 10)
    assert isinstance(shown["seconds_left"], int)


def test_progress_is_not_saved_over_a_document_that_has_finished(
    settings: Any, api: TestClient, sql: Any
) -> None:
    from app.db.session import create_engine

    boss = admin(api)
    space_id = new_space(boss)
    document = boss.post(f"/spaces/{space_id}/documents", files={"file": ("a.md", NOTE)}).json()
    wait_until_read(boss, space_id)  # ready
    progress = Progress()
    progress.begin("reading", 10)

    async def late_save() -> None:
        engine = create_engine(settings)
        try:
            task = asyncio.create_task(
                indexing._publish_progress(engine, uuid.UUID(document["id"]), progress, 0.05)
            )
            await asyncio.sleep(0.3)
            await indexing._stop_publishing(task)
        finally:
            await engine.dispose()

    asyncio.run(late_save())

    [row] = sql("SELECT progress_stage FROM documents WHERE id = :i", {"i": document["id"]})
    assert row[0] is None


def test_a_document_that_could_not_be_read_is_marked_failed_with_no_progress_left(
    api: TestClient, sql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(indexing, "PROGRESS_SAVE_SECONDS", 0.01)
    boss = admin(api)
    space_id = new_space(boss)

    added = boss.post(f"/spaces/{space_id}/documents", files={"file": ("blank.md", b"  \n")}).json()
    finished = wait_until_read(boss, space_id)

    assert finished["status"] == "failed" and finished["progress"] is None
    [row] = sql(
        "SELECT progress_stage, progress_done, progress_total, progress_started_at "
        "FROM documents WHERE id = :i",
        {"i": added["id"]},
    )
    assert tuple(row) == (None, None, None, None)


def test_a_finished_document_has_no_progress_left_on_it(
    api: TestClient, sql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(indexing, "PROGRESS_SAVE_SECONDS", 0.01)  # save while it is being read
    boss = admin(api)
    space_id = new_space(boss)

    added = boss.post(
        f"/spaces/{space_id}/documents", files={"file": ("p.pdf", make_pdf(["One.", "Two."]))}
    ).json()
    finished = wait_until_read(boss, space_id)

    assert finished["status"] == "ready" and finished["progress"] is None
    [row] = sql(
        "SELECT progress_stage, progress_done, progress_total, progress_started_at "
        "FROM documents WHERE id = :i",
        {"i": added["id"]},
    )
    assert tuple(row) == (None, None, None, None)
