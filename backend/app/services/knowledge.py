"""Instructions, glossary, example SQL and documents, and searching them.

Everything is indexed as it changes (app/services/indexing.py). Only editors see the search
stages; the AI will use the same retrieval from Step 7.
"""

import asyncio
import functools
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path

import anyio
from fastapi import UploadFile
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.db.models import Chunk, Document, DocumentStatus, KnowledgeItem, SpaceMember, User
from app.engine.duckdb_engine import QueryFailedError
from app.rag import retrieval
from app.rag.parsing import DOCUMENT_TYPES
from app.schemas.knowledge import (
    IndexStatus,
    KnowledgeCreate,
    KnowledgeUpdate,
    PassageOut,
    RebuildOut,
    RecheckOut,
    ReembedOut,
    SearchHit,
    SearchOut,
    SuggestionApprove,
    SuggestionCreate,
)
from app.schemas.spaces import QueryResultOut
from app.services import engines, indexing, notifications
from app.services.spaces import SpaceAccess, run_sql, save_upload, space_folder

logger = logging.getLogger(__name__)

SNIPPET_CHARS = 240


# ── Instructions, glossary, example SQL ──────────────────────────────────────


async def list_items(
    session: AsyncSession, space_id: uuid.UUID, kind: str | None = None
) -> list[KnowledgeItem]:
    query = select(KnowledgeItem).where(
        KnowledgeItem.space_id == space_id, KnowledgeItem.status == "active"
    )
    if kind:
        query = query.where(KnowledgeItem.kind == kind)
    return list(await session.scalars(query.order_by(KnowledgeItem.created_at)))


async def _get_item(
    session: AsyncSession, access: SpaceAccess, item_id: uuid.UUID
) -> KnowledgeItem:
    item = await session.get(KnowledgeItem, item_id)
    if item is None or item.space_id != access.space.id:
        raise NotFoundError("That item does not exist in this space.")
    return item


async def _check_sql(
    session: AsyncSession, space_id: uuid.UUID, sql: str, settings: Settings
) -> None:
    """An example is saved only when it passes the SQL guard and really runs on this space's data
    (a query can be well-formed and still name a column that does not exist)."""
    engine = await engines.for_space(session, space_id, settings)
    checked = engine.check(sql)
    try:
        await engine.run(
            session, checked, max_rows=1, timeout_seconds=settings.query_timeout_seconds
        )
    except QueryFailedError as exc:
        raise AppError(
            f"This SQL does not run on the space's data: {exc.message}", code="validation_error"
        ) from None


async def create_item(
    session: AsyncSession,
    access: SpaceAccess,
    user: User,
    data: KnowledgeCreate,
    settings: Settings,
) -> KnowledgeItem:
    if data.kind == "example_sql":
        await _check_sql(session, access.space.id, data.body, settings)
    item = KnowledgeItem(
        space_id=access.space.id,
        kind=data.kind,
        title=data.title,
        body=data.body,
        trusted=data.trusted,
        note=data.note,
        checked_at=datetime.now(UTC) if data.kind == "example_sql" else None,
        created_by=user.id,
    )
    session.add(item)
    await session.commit()
    await indexing.items_changed(session, access.space.id, settings)
    return item


async def update_item(
    session: AsyncSession,
    access: SpaceAccess,
    item_id: uuid.UUID,
    data: KnowledgeUpdate,
    settings: Settings,
) -> KnowledgeItem:
    item = await _get_item(session, access, item_id)
    title = item.title if data.title is None else data.title
    body = item.body if data.body is None else data.body
    trusted = item.trusted if data.trusted is None else data.trusted
    note = item.note if data.note is None else data.note
    if not body or (item.kind in {"glossary", "example_sql", "clarification"} and not title):
        raise AppError("The text can't be empty.", code="validation_error")
    if item.kind != "example_sql" and (trusted or note):
        raise AppError("Only example SQL can be trusted or have guidance.", code="validation_error")
    if item.kind == "example_sql":
        await _check_sql(session, access.space.id, body, settings)
        item.check_error, item.checked_at = (
            None,
            datetime.now(UTC),
        )  # it runs: any old problem is fixed
    item.title, item.body, item.trusted, item.note = title, body, trusted, note
    await session.commit()
    await indexing.items_changed(session, access.space.id, settings)
    return item


async def recheck_examples(
    session: AsyncSession, space_id: uuid.UUID, settings: Settings
) -> RecheckOut:
    """Run every example query again. One that no longer runs (a table or column it uses was
    removed or changed) is marked with the reason and left out of the search index, so it stops
    teaching the AI something that fails; one that runs again is put back. An example that cannot
    be tried at all (the database could not be reached) keeps its last result."""
    items = list(
        await session.scalars(
            select(KnowledgeItem).where(
                KnowledgeItem.space_id == space_id,
                KnowledgeItem.kind == "example_sql",
                KnowledgeItem.status == "active",
            )
        )
    )
    checked = broken = 0
    changed = False
    for item in items:
        try:
            await _check_sql(session, space_id, item.body, settings)
            error = None
        except AppError as exc:
            error = exc.message
        except Exception:
            logger.warning("Could not re-check example %s", item.id, exc_info=True)
            continue
        checked += 1
        broken += error is not None
        changed = changed or (error is None) != (item.check_error is None)
        item.check_error, item.checked_at = error, datetime.now(UTC)
    await session.commit()
    if changed:
        await indexing.items_changed(session, space_id, settings)
    return RecheckOut(checked=checked, broken=broken)


async def record_example_use(
    session: AsyncSession, space_id: uuid.UUID, shown: list[str], ran: str
) -> None:
    """After an answer: count each example SQL the AI was shown, and the one whose SQL ran.

    Matching is on the SQL text (the same rule as the Trusted mark), so it needs no ids in the
    search index. Counting never breaks an answer: a failure is logged and skipped.
    """
    if not shown:
        return
    try:
        items = await session.scalars(
            select(KnowledgeItem).where(
                KnowledgeItem.space_id == space_id,
                KnowledgeItem.kind == "example_sql",
                KnowledgeItem.status == "active",
            )
        )
        now = datetime.now(UTC)
        for item in items:
            if not any(_same_sql(item.body, sql) for sql in shown):
                continue
            values: dict[str, object] = {"shown_count": KnowledgeItem.shown_count + 1}
            if _same_sql(item.body, ran):
                values |= {"used_count": KnowledgeItem.used_count + 1, "last_used_at": now}
            await session.execute(
                update(KnowledgeItem)
                .where(KnowledgeItem.id == item.id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
        await session.commit()
    except Exception:
        await session.rollback()
        logger.warning("could not count example use", exc_info=True)


# ── Suggested examples (proposed by people who cannot edit, approved by editors) ──────────


def _same_sql(a: str, b: str) -> bool:
    """The rule chat.context.normalise_sql uses: case, spacing and a last ';' do not matter."""
    return " ".join(a.strip().rstrip(";").lower().split()) == " ".join(
        b.strip().rstrip(";").lower().split()
    )


async def _editors_of(session: AsyncSession, space_id: uuid.UUID) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(SpaceMember.user_id).where(
            SpaceMember.space_id == space_id, SpaceMember.role == "editor"
        )
    )
    return list(rows)


async def list_suggestions(
    session: AsyncSession, space_id: uuid.UUID
) -> list[tuple[KnowledgeItem, str | None]]:
    """Waiting suggestions, oldest first, each with the name of who suggested it."""
    items = list(
        await session.scalars(
            select(KnowledgeItem)
            .where(KnowledgeItem.space_id == space_id, KnowledgeItem.status == "suggested")
            .order_by(KnowledgeItem.created_at)
        )
    )
    ids = {i.created_by for i in items if i.created_by}
    names: dict[uuid.UUID, str] = {}
    if ids:
        rows = await session.execute(select(User.id, User.full_name).where(User.id.in_(ids)))
        names = {user_id: name for user_id, name in rows.all()}
    return [(item, names.get(item.created_by) if item.created_by else None) for item in items]


async def suggest_example(
    session: AsyncSession,
    access: SpaceAccess,
    user: User,
    data: SuggestionCreate,
    settings: Settings,
) -> KnowledgeItem:
    """Anyone who can ask in the space may propose an example. It must run on the space's data
    and not repeat one that is already there or waiting; it then waits for an editor."""
    await _check_sql(session, access.space.id, data.body, settings)
    known = await session.scalars(
        select(KnowledgeItem.body).where(
            KnowledgeItem.space_id == access.space.id, KnowledgeItem.kind == "example_sql"
        )
    )
    if any(_same_sql(body, data.body) for body in known):
        raise ConflictError(
            "This query is already an example here, or is waiting for an editor.",
            code="duplicate_example",
        )
    item = KnowledgeItem(
        space_id=access.space.id,
        kind="example_sql",
        status="suggested",
        title=data.title,
        body=data.body,
        trusted=False,
        checked_at=datetime.now(UTC),
        created_by=user.id,
    )
    session.add(item)
    await session.commit()
    await notifications.notify(
        session,
        [editor for editor in await _editors_of(session, access.space.id) if editor != user.id],
        kind="example_suggested",
        level="info",
        title=f"{user.full_name} suggested an example in {access.space.name}",
        body=data.title[:300],
        link=f"/spaces/{access.space.id}?tab=knowledge",
        dedupe_key=f"example_suggested:{access.space.id}",
        dedupe_minutes=10,  # a burst of suggestions is one nudge, not many
    )
    return item


async def _get_suggestion(
    session: AsyncSession, access: SpaceAccess, item_id: uuid.UUID
) -> KnowledgeItem:
    item = await _get_item(session, access, item_id)
    if item.status != "suggested":
        raise NotFoundError("That suggestion does not exist (it may already have been reviewed).")
    return item


async def preview_suggestion(
    session: AsyncSession,
    access: SpaceAccess,
    item_id: uuid.UUID,
    settings: Settings,
    rows: int = 10,
) -> QueryResultOut:
    """The first rows the suggested SQL gives, as this editor may see them: run now, under their
    own access rules, and never stored (the person who suggested it may see more than they do)."""
    item = await _get_suggestion(session, access, item_id)
    result = await run_sql(session, access, item.body, settings)
    shown = result.rows[:rows]
    return result.model_copy(
        update={"rows": shown, "truncated": result.truncated or len(shown) < len(result.rows)}
    )


async def approve_suggestion(
    session: AsyncSession,
    access: SpaceAccess,
    item_id: uuid.UUID,
    data: SuggestionApprove,
    settings: Settings,
) -> KnowledgeItem:
    """The suggestion becomes an ordinary example (searchable, shown to the AI), optionally edited
    first and marked Trusted. The SQL is checked again: the data may have changed since."""
    item = await _get_suggestion(session, access, item_id)
    title = item.title if data.title is None else data.title
    body = item.body if data.body is None else data.body
    note = item.note if data.note is None else data.note
    await _check_sql(session, access.space.id, body, settings)
    item.title, item.body, item.note = title, body, note
    item.trusted, item.status = data.trusted, "active"
    item.check_error, item.checked_at = None, datetime.now(UTC)
    suggester, question = item.created_by, item.title
    await session.commit()
    await indexing.items_changed(session, access.space.id, settings)
    await notifications.notify(
        session,
        [suggester],
        kind="example_reviewed",
        level="success",
        title="Your example was approved",
        body=f"“{question[:200]}” is now an example in {access.space.name}.",
        link=f"/spaces/{access.space.id}?tab=knowledge",
    )
    return item


async def reject_suggestion(
    session: AsyncSession,
    access: SpaceAccess,
    item_id: uuid.UUID,
    reason: str,
) -> None:
    """The suggestion is removed and the person who made it is told why."""
    item = await _get_suggestion(session, access, item_id)
    suggester, question = item.created_by, item.title
    await session.delete(item)
    await session.commit()
    await notifications.notify(
        session,
        [suggester],
        kind="example_reviewed",
        level="warning",
        title="Your example was not added",
        body=f"“{question[:120]}”: {reason}",
        link=f"/spaces/{access.space.id}",
    )


async def recheck_examples_quietly(
    session: AsyncSession, space_id: uuid.UUID, settings: Settings
) -> None:
    """After the space's tables change: never fails the change that caused it."""
    try:
        await recheck_examples(session, space_id, settings)
    except Exception:
        await session.rollback()
        logger.exception("Could not re-check the example queries")


async def delete_item(
    session: AsyncSession, access: SpaceAccess, item_id: uuid.UUID, settings: Settings
) -> None:
    await session.delete(await _get_item(session, access, item_id))
    await session.commit()
    await indexing.items_changed(session, access.space.id, settings)


# ── Documents ────────────────────────────────────────────────────────────────


async def list_documents(
    session: AsyncSession, space_id: uuid.UUID, conversation_id: uuid.UUID | None = None
) -> list[Document]:
    """The space's documents, or (with a conversation) the ones added in that chat."""
    own = (
        Document.conversation_id.is_(None)
        if conversation_id is None
        else Document.conversation_id == conversation_id
    )
    return list(
        await session.scalars(
            select(Document).where(Document.space_id == space_id, own).order_by(Document.created_at)
        )
    )


async def uploader_names(
    session: AsyncSession, documents: list[Document]
) -> dict[uuid.UUID | None, str]:
    ids = {d.created_by for d in documents if d.created_by}
    if not ids:
        return {}
    rows = await session.execute(select(User.id, User.full_name).where(User.id.in_(ids)))
    return {user_id: name for user_id, name in rows.all()}


async def _space_document(
    session: AsyncSession, access: SpaceAccess, document_id: uuid.UUID
) -> Document:
    document = await session.get(Document, document_id)
    if (
        document is None
        or document.space_id != access.space.id
        or document.conversation_id is not None
    ):
        raise NotFoundError("That document does not exist in this space.")
    return document


async def rename_document(
    session: AsyncSession, access: SpaceAccess, document_id: uuid.UUID, title: str
) -> Document:
    document = await _space_document(session, access, document_id)
    document.title = title
    if document.status == DocumentStatus.READY.value:
        document.status = DocumentStatus.PROCESSING.value
    await session.commit()
    return document


async def prepare_reread(
    session: AsyncSession, access: SpaceAccess, document_id: uuid.UUID
) -> Document:
    document = await _space_document(session, access, document_id)
    document.status = DocumentStatus.PROCESSING.value
    document.error = None
    await session.commit()
    return document


def _title(filename: str) -> str:
    return Path(filename).stem.replace("_", " ").replace("-", " ").strip() or filename


async def add_document(
    session: AsyncSession,
    access: SpaceAccess,
    user: User,
    upload: UploadFile,
    settings: Settings,
    conversation_id: uuid.UUID | None = None,
) -> Document:
    filename = Path(upload.filename or "document").name
    extension = Path(filename).suffix.lower()
    if extension not in DOCUMENT_TYPES:
        kinds = ", ".join(sorted(DOCUMENT_TYPES))
        raise AppError(f"This file type can't be used. Upload one of: {kinds}.", code="file_type")
    folder = space_folder(settings, access.space.id) / "documents"
    path = await save_upload(upload, folder, extension, settings.max_upload_mb)
    document = Document(
        space_id=access.space.id,
        filename=filename,
        title=_title(filename),
        storage_path=str(path),
        size_bytes=(await anyio.Path(path).stat()).st_size,
        status=DocumentStatus.PROCESSING.value,
        parser=settings.document_parser,
        created_by=user.id,
        conversation_id=conversation_id,
    )
    session.add(document)
    await session.commit()
    return document


async def _tell_document(session: AsyncSession, document: Document) -> None:
    """The person who uploaded it hears that it is ready to use, or why it was not."""
    ready = document.status == DocumentStatus.READY.value
    place = (
        f"/spaces/{document.space_id}/chat/{document.conversation_id}"
        if document.conversation_id
        else f"/spaces/{document.space_id}?tab=library"
    )
    await notifications.notify(
        session,
        [document.created_by],
        kind="document_ready" if ready else "document_failed",
        level="success" if ready else "error",
        title=f"{document.filename} is ready"
        if ready
        else f"{document.filename} could not be read",
        body=(
            f"{document.chunk_count} sections are searchable now."
            if ready
            else (document.error or "The file could not be read.")[:300]
        ),
        link=place,
    )


def schedule_indexing(
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: set[asyncio.Task],
    document_id: uuid.UUID,
    settings: Settings,
) -> None:
    """Read and index a saved document in the background, so the upload request can end (and the
    page can be refreshed) without losing the work. The document is `processing` until then."""

    async def work() -> None:
        async with sessionmaker() as session:
            document = await session.get(Document, document_id)
            if document is not None and document.status == DocumentStatus.PROCESSING.value:
                await indexing.index_document(session, document, settings)
                await _tell_document(session, document)

    task = asyncio.create_task(work())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def fail_interrupted_documents(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Documents left 'processing' by a restart will never finish: say so, so they can be
    deleted and uploaded again."""
    async with sessionmaker() as session:
        result = await session.execute(
            update(Document)
            .where(Document.status == DocumentStatus.PROCESSING.value)
            .values(
                status=DocumentStatus.FAILED.value,
                error="The app restarted while this document was being read. Upload it again.",
            )
        )
        await session.commit()
        return result.rowcount or 0


async def delete_document(
    session: AsyncSession,
    access: SpaceAccess,
    document_id: uuid.UUID,
    conversation_id: uuid.UUID | None = None,
) -> None:
    document = await session.get(Document, document_id)
    if (
        document is None
        or document.space_id != access.space.id
        or document.conversation_id != conversation_id
    ):
        raise NotFoundError("That document does not exist in this space.")
    path = Path(document.storage_path)
    await indexing.remove_document(session, document)
    await session.delete(document)
    await session.commit()
    await anyio.Path(path).unlink(missing_ok=True)


# ── Index and search ─────────────────────────────────────────────────────────


async def status(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> IndexStatus:
    counts = dict(
        (
            await session.execute(
                select(Chunk.source_type, func.count())
                .where(Chunk.space_id == space_id, Chunk.conversation_id.is_(None))
                .group_by(Chunk.source_type)
            )
        ).all()
    )
    documents = await list_documents(session, space_id)
    return IndexStatus(
        chunks=counts,
        documents=len(documents),
        failed_documents=sum(d.status == DocumentStatus.FAILED.value for d in documents),
        embedding_model=await indexing.space_embedding_model(session, space_id, settings),
        hosted_embeddings=await indexing.hosted_allowed(session, space_id),
        embedding_provider=settings.embedding_provider,
        stale_chunks=await indexing.count_stale_chunks(session, space_id, settings),
        rerank_model=settings.rerank_model,
        chunk_tokens=settings.chunk_tokens,
        chunk_overlap_tokens=settings.chunk_overlap_tokens,
        document_parser=settings.document_parser,
    )


_reembedding: set[uuid.UUID] = set()  # spaces being re-embedded right now


async def start_reembed(
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    tasks: set[asyncio.Task],
    space_id: uuid.UUID,
    settings: Settings,
) -> ReembedOut:
    """Move every chunk of the space to the current embedding model, in the background (the
    request ends at once; the status shows `stale_chunks` going down)."""
    stale = await indexing.count_stale_chunks(session, space_id, settings)
    if stale == 0 or space_id in _reembedding:
        return ReembedOut(stale=stale, started=False)
    _reembedding.add(space_id)

    async def work() -> None:
        try:
            async with sessionmaker() as own:
                moved = await indexing.reembed_space(own, space_id, settings)
                logger.info("re-embedded %s chunks of space %s", moved, space_id)
        except Exception:
            logger.exception("Could not re-embed space %s", space_id)
        finally:
            _reembedding.discard(space_id)

    task = asyncio.create_task(work())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return ReembedOut(stale=stale, started=True)


async def rebuild(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> RebuildOut:
    counts = await indexing.rebuild(session, space_id, settings)
    return RebuildOut(added=counts.added, updated=counts.updated, removed=counts.removed)


async def search(
    session: AsyncSession, access: SpaceAccess, query: str, settings: Settings
) -> SearchOut:
    embedder = await indexing.load_embedder(settings, session, access.space.id)
    reranker = await indexing.load_reranker(settings)
    result = await retrieval.search(
        session,
        access.space.id,
        query,
        embedder=embedder,
        rerank=functools.partial(_rerank, reranker),
        threshold=settings.rerank_threshold,
    )
    return SearchOut(
        query=result.query,
        hits=[
            SearchHit(
                id=c.id,
                source_type=c.source_type,
                header=c.header,
                snippet=_snippet(c.text),
                vector_rank=c.vector_rank,
                vector_distance=None if c.vector_distance is None else round(c.vector_distance, 4),
                bm25_rank=c.bm25_rank,
                bm25_score=None if c.bm25_score is None else round(c.bm25_score, 3),
                fused_rank=c.fused_rank,
                rerank_score=None if c.rerank_score is None else round(c.rerank_score, 3),
                final_rank=c.final_rank,
            )
            for c in result.candidates
        ],
        passages=[
            PassageOut(
                header=p.header,
                text=p.text,
                source_type=p.source_type,
                score=round(p.score, 3),
                chunk_ids=list(p.chunk_ids),
                meta=p.meta,
            )
            for p in result.passages
        ],
        timings_ms=result.timings_ms,
    )


def _rerank(reranker, query: str, passages: list[str]) -> list[float]:
    return reranker.score(query, passages)


def _snippet(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SNIPPET_CHARS else flat[: SNIPPET_CHARS - 1] + "…"
