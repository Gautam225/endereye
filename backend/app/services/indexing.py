"""Keeps a space's searchable chunks in step with its tables, metadata, and knowledge.

Schema cards, instructions, glossary terms and example SQL are cheap to rebuild: chunks whose
content did not change keep their vectors, and only new or changed ones are embedded. A
document is parsed and chunked once, when it is added (or when the index is rebuilt).
"""

import asyncio
import contextlib
import functools
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models import (
    Chunk,
    ChunkType,
    DbConnection,
    Document,
    DocumentStatus,
    KnowledgeItem,
    Space,
    SpaceColumn,
    SpaceJoin,
    SpaceTable,
    SqlExpression,
)
from app.rag import cards
from app.rag.cards import ChunkSpec
from app.rag.chunking import Splitter
from app.rag.constants import EMBEDDING_DIM
from app.rag.models import Embedder, ModelConfig, Reranker, get_embedder, get_reranker
from app.rag.ocr import OcrOptions
from app.rag.parsing import Progress, read_document
from app.rag.remote import RemoteConfig
from app.services.spaces import in_thread

logger = logging.getLogger(__name__)

SCHEMA_TYPES = {ChunkType.TABLE.value, ChunkType.COLUMN.value}
ITEM_TYPES = {
    ChunkType.INSTRUCTION.value,
    ChunkType.GLOSSARY.value,
    ChunkType.EXAMPLE_SQL.value,
    ChunkType.CLARIFICATION.value,
    ChunkType.EXPRESSION.value,
}
DOCUMENT_TYPES = {ChunkType.DOCUMENT.value}


@dataclass(frozen=True, slots=True)
class SyncCounts:
    added: int = 0
    updated: int = 0
    removed: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)


# ── Models ───────────────────────────────────────────────────────────────────


def model_config(settings: Settings, *, hosted: bool = True) -> ModelConfig:
    """The models in use. `hosted=False` is the local model only (spaces that keep data in)."""
    models_dir = settings.models_dir
    if not models_dir.is_absolute():
        from app.core.config import PROJECT_ROOT

        models_dir = PROJECT_ROOT / models_dir
    remote = None
    if hosted and settings.embedding_provider == "openrouter":
        remote = RemoteConfig(
            query_budget=settings.embedding_query_timeout_seconds,
            base_url=settings.openrouter_base_url,
            model=settings.openrouter_embedding_model,
            api_keys=tuple(key.get_secret_value() for key in settings.openrouter_api_keys),
            dimensions=EMBEDDING_DIM,
            batch_size=settings.embedding_batch_size,
            concurrency=settings.embedding_concurrency,
            timeout=settings.embedding_timeout_seconds,
            cooldown=settings.llm_rate_limit_cooldown_seconds,
            app_name=settings.app_name,
        )
    return ModelConfig(settings.embedding_model, settings.rerank_model, models_dir, remote)


async def hosted_allowed(session: AsyncSession, space_id: uuid.UUID) -> bool:
    """May this space's text be sent to a hosted embedding model? Not when a database connection
    it uses keeps its results from the AI service: a space built on data its owner wants kept in
    stays on the local model, with its documents and notes."""
    blocked = await session.scalar(
        select(func.count())
        .select_from(SpaceTable)
        .join(DbConnection, DbConnection.id == SpaceTable.connection_id)
        .where(SpaceTable.space_id == space_id, DbConnection.share_results_with_ai.is_(False))
    )
    return not blocked


async def load_embedder(
    settings: Settings, session: AsyncSession | None = None, space_id: uuid.UUID | None = None
) -> Embedder:
    """The embedder for a space. Without a session and space, the one for the deployment."""
    hosted = True
    if session is not None and space_id is not None:
        hosted = await hosted_allowed(session, space_id)
    return await in_thread(get_embedder, model_config(settings, hosted=hosted))


async def space_embedding_model(
    session: AsyncSession, space_id: uuid.UUID, settings: Settings
) -> str:
    """The model this space's vectors should come from, with the current settings."""
    if settings.embedding_provider == "openrouter" and await hosted_allowed(session, space_id):
        return settings.openrouter_embedding_model
    return settings.embedding_model


async def load_reranker(settings: Settings) -> Reranker:
    return await in_thread(get_reranker, model_config(settings))


def make_splitter(embedder: Embedder, settings: Settings) -> Splitter:
    return Splitter(
        embedder.count,
        embedder.tail,
        text_tokens=settings.chunk_tokens,
        overlap_tokens=settings.chunk_overlap_tokens,
    )


# ── Storing chunks ───────────────────────────────────────────────────────────


async def sync_chunks(
    session: AsyncSession,
    space_id: uuid.UUID,
    specs: list[ChunkSpec],
    *,
    types: set[str],
    embedder: Embedder,
    source_key: str | None = None,
    conversation_id: uuid.UUID | None = None,
) -> SyncCounts:
    """Make the stored chunks of these types (optionally of one source) equal `specs`."""
    query = select(
        Chunk.id, Chunk.source_key, Chunk.position, Chunk.content_hash, Chunk.embedding_model
    ).where(Chunk.space_id == space_id, Chunk.source_type.in_(types))
    if source_key is not None:
        query = query.where(Chunk.source_key == source_key)
    existing = {(row[1], row[2]): (row[0], row[3], row[4]) for row in await session.execute(query)}
    wanted = {(spec.source_key, spec.position): spec for spec in specs}

    removed = [chunk_id for key, (chunk_id, _, _) in existing.items() if key not in wanted]
    # Unchanged text keeps its vector, unless some other model made it. The local model counts as
    # current beside a hosted one: it makes the vectors while the hosted one is down, and the
    # re-embed job moves those later, so a save does not redo them on a slow CPU.
    current = {embedder.model_name} | (
        {embedder.fallback.model_name} if embedder.fallback else set()
    )
    changed = [
        spec
        for key, spec in wanted.items()
        if key not in existing
        or existing[key][1] != spec.content_hash
        or existing[key][2] not in current
    ]
    if not removed and not changed:
        return SyncCounts()

    made_by = embedder.model_name
    vectors: list[list[float]] = []
    if changed:
        vectors, made_by = await in_thread(
            embedder.embed_tagged, [spec.embed_text for spec in changed]
        )
    if removed:
        await session.execute(delete(Chunk).where(Chunk.id.in_(removed)))
    added = updated = 0
    new_rows = []
    for spec, vector in zip(changed, vectors, strict=True):
        values = {
            "source_type": spec.source_type,
            "header": spec.header,
            "text": spec.text,
            "meta": spec.meta,
            "content_hash": spec.content_hash,
            "embedding": vector,
            "embedding_model": made_by,
            "conversation_id": conversation_id,
        }
        found = existing.get((spec.source_key, spec.position))
        if found is None:
            new_rows.append(
                {
                    "space_id": space_id,
                    "source_key": spec.source_key,
                    "position": spec.position,
                    **values,
                }
            )
            added += 1
        else:
            await session.execute(update(Chunk).where(Chunk.id == found[0]).values(**values))
            updated += 1
    if new_rows:
        await session.execute(insert(Chunk), new_rows)
    await session.execute(
        update(Space).where(Space.id == space_id).values(index_version=Space.index_version + 1)
    )
    await session.commit()
    return SyncCounts(added, updated, len(removed))


# ── Schema, items, documents ─────────────────────────────────────────────────


async def load_schema(
    session: AsyncSession, space_id: uuid.UUID
) -> tuple[list[cards.TableInfo], list[cards.JoinInfo]]:
    tables = list(
        await session.scalars(
            select(SpaceTable).where(SpaceTable.space_id == space_id).order_by(SpaceTable.name)
        )
    )
    columns = list(
        await session.scalars(
            select(SpaceColumn)
            .where(SpaceColumn.table_id.in_([t.id for t in tables]))
            .order_by(SpaceColumn.table_id, SpaceColumn.position)
        )
    )
    names = {t.id: t.name for t in tables}
    infos = [
        cards.TableInfo(
            str(t.id),
            t.name,
            t.description,
            t.row_count,
            tuple(
                cards.ColumnInfo(
                    str(c.id),
                    c.name,
                    c.type,
                    c.description,
                    tuple(c.synonyms),
                    c.hidden,
                    c.share_values,
                    c.stats,
                )
                for c in columns
                if c.table_id == t.id
            ),
            approximate=t.source_type == "external",
        )
        for t in tables
    ]
    joins = [
        cards.JoinInfo(
            names[j.left_table_id],
            j.left_column,
            names[j.right_table_id],
            j.right_column,
            j.relationship,
        )
        # A join found by looking at names and values is only a guess until an editor confirms it.
        for j in await session.scalars(
            select(SpaceJoin).where(SpaceJoin.space_id == space_id, SpaceJoin.confirmed.is_(True))
        )
    ]
    return infos, joins


async def reindex_schema(
    session: AsyncSession, space_id: uuid.UUID, settings: Settings
) -> SyncCounts:
    embedder = await load_embedder(settings, session, space_id)
    tables, joins = await load_schema(session, space_id)
    specs = cards.schema_chunks(tables, joins, make_splitter(embedder, settings))
    return await sync_chunks(session, space_id, specs, types=SCHEMA_TYPES, embedder=embedder)


async def reindex_items(
    session: AsyncSession, space_id: uuid.UUID, settings: Settings
) -> SyncCounts:
    embedder = await load_embedder(settings, session, space_id)
    items = await session.scalars(
        select(KnowledgeItem)
        .where(KnowledgeItem.space_id == space_id, KnowledgeItem.status == "active")
        .order_by(KnowledgeItem.created_at)
    )
    infos = [
        cards.ItemInfo(
            str(i.id), i.kind, i.title, i.body, i.trusted, i.note, i.check_error is not None
        )
        for i in items
    ]
    splitter = make_splitter(embedder, settings)
    expressions = await session.scalars(
        select(SqlExpression)
        .where(SqlExpression.space_id == space_id)
        .order_by(SqlExpression.created_at)
    )
    definitions = [
        cards.ExpressionInfo(
            str(e.id),
            e.name,
            e.type,
            e.expression,
            e.table_name,
            e.description,
            tuple(e.synonyms),
            e.is_default,
        )
        for e in expressions
    ]
    specs = cards.item_chunks(infos, splitter) + cards.expression_chunks(definitions, splitter)
    return await sync_chunks(session, space_id, specs, types=ITEM_TYPES, embedder=embedder)


PROGRESS_SAVE_SECONDS = 1.5  # about as often as the library asks (see documentsPollInterval)


async def _publish_progress(
    bind: Any, document_id: uuid.UUID, progress: Progress, every: float
) -> None:
    """Save how far the reading has got, now and every little while, until cancelled. It uses its
    own session (the indexing one is busy) and never fails the indexing: a missed save only means
    the library shows slightly old progress."""
    last = None
    while True:
        state = progress.snapshot()
        if state[0] is not None and state != last:
            stage, done, total, started = state
            try:
                async with AsyncSession(bind, expire_on_commit=False) as own:
                    await own.execute(
                        update(Document)
                        .where(
                            Document.id == document_id,
                            Document.status == DocumentStatus.PROCESSING.value,
                        )
                        .values(
                            progress_stage=stage,
                            progress_done=done,
                            progress_total=total,
                            progress_started_at=started,
                        )
                    )
                    await own.commit()
                last = state
            except Exception:
                logger.debug("Could not save the reading progress", exc_info=True)
        await asyncio.sleep(every)


async def _stop_publishing(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _clear_progress(session: AsyncSession, document_id: uuid.UUID) -> None:
    """An explicit UPDATE: the loaded document never saw the saved progress, so setting its
    attributes to None would change nothing as far as the session can tell. It takes the id, not
    the document: after a rollback the document is expired and reading it would hit the database
    from async code."""
    await session.execute(
        update(Document)
        .where(Document.id == document_id)
        .values(
            progress_stage=None,
            progress_done=None,
            progress_total=None,
            progress_started_at=None,
        )
    )


async def index_document(
    session: AsyncSession, document: Document, settings: Settings
) -> SyncCounts:
    """Parse a stored document into Markdown, chunk it, and index it. Marks failure on it. While
    it works, how far it has got is saved on the document for the library to show."""
    embedder = await load_embedder(settings, session, document.space_id)
    document_id = document.id  # read now: a rollback below expires the document
    progress = Progress()
    publisher = asyncio.create_task(
        _publish_progress(session.bind, document_id, progress, PROGRESS_SAVE_SECONDS)
    )
    try:
        reading = await in_thread(
            read_document,
            Path(document.storage_path),
            document.parser,
            document.filename,
            OcrOptions(settings.document_ocr, settings.document_ocr_max_pages),
            progress,
        )
        pages = reading.pages
        progress.begin("indexing")
        specs = cards.document_chunks(
            str(document.id),
            document.title,
            document.filename,
            pages,
            make_splitter(embedder, settings),
        )
        counts = await sync_chunks(
            session,
            document.space_id,
            specs,
            types=DOCUMENT_TYPES,
            embedder=embedder,
            source_key=f"doc:{document.id}",
            conversation_id=document.conversation_id,
        )
    except Exception as exc:
        await _stop_publishing(publisher)
        await session.rollback()
        document.status = DocumentStatus.FAILED.value
        document.error = str(exc)[:1000] or type(exc).__name__
        document.chunk_count = 0
        await _clear_progress(session, document_id)
        await session.commit()
        logger.warning("Could not index document %s: %s", document.filename, exc)
        return SyncCounts()
    finally:
        await _stop_publishing(publisher)  # (again, harmless, when it already stopped above)
    document.status = DocumentStatus.READY.value
    document.error = None
    await _clear_progress(session, document_id)
    document.chunk_count = len(specs)
    numbers = [p.number for p in pages if p.number is not None]
    document.page_count = max(numbers) if numbers else None
    document.ocr_pages = [p.number for p in pages if p.ocr and p.number is not None]
    document.unread_pages = reading.unread
    await session.commit()
    return counts


async def remove_document(session: AsyncSession, document: Document) -> None:
    await session.execute(
        delete(Chunk).where(
            Chunk.space_id == document.space_id, Chunk.source_key == f"doc:{document.id}"
        )
    )
    await session.execute(
        update(Space)
        .where(Space.id == document.space_id)
        .values(index_version=Space.index_version + 1)
    )


async def count_stale_chunks(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> int:
    """Chunks whose vector was made by a model other than the one this space should use."""
    return int(
        await session.scalar(
            select(func.count()).where(
                Chunk.space_id == space_id,
                Chunk.embedding_model != await space_embedding_model(session, space_id, settings),
            )
        )
        or 0
    )


REEMBED_BATCH = 128


async def reembed_space(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> int:
    """Make every chunk's vector with the active model, from the text already stored: nothing is
    read from the files again, so a big PDF is not OCRed a second time.

    Done in batches, each saved as it goes: a stop (a restart, a provider outage) loses nothing,
    and running it again carries on with what is left. Until a chunk is moved, search still
    finds it by its words. Returns how many chunks were moved."""
    embedder = await load_embedder(settings, session, space_id)
    model = embedder.model_name
    moved = 0
    while True:
        rows = (
            await session.execute(
                select(Chunk.id, Chunk.header, Chunk.text)
                .where(Chunk.space_id == space_id, Chunk.embedding_model != model)
                .order_by(Chunk.id)
                .limit(REEMBED_BATCH)
            )
        ).all()
        if not rows:
            break
        vectors, made_by = await in_thread(
            embedder.embed_tagged, [f"{row[1]}\n{row[2]}" for row in rows]
        )
        if made_by != model:
            # The hosted model is down and the local one answered: moving chunks to it would not
            # get them any closer to `model`, and would loop. Stop; run it again later.
            logger.warning("Re-embed of space %s paused: %s is not available", space_id, model)
            break
        for (chunk_id, _, _), vector in zip(rows, vectors, strict=True):
            await session.execute(
                update(Chunk)
                .where(Chunk.id == chunk_id)
                .values(embedding=vector, embedding_model=model)
            )
        await session.commit()
        moved += len(rows)
    if moved:
        await session.execute(
            update(Space).where(Space.id == space_id).values(index_version=Space.index_version + 1)
        )
        await session.commit()
    return moved


async def rebuild(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> SyncCounts:
    """Rebuild everything for a space: schema, items, and every stored document."""
    total = [
        await reindex_schema(session, space_id, settings),
        await reindex_items(session, space_id, settings),
    ]
    documents = await session.scalars(select(Document).where(Document.space_id == space_id))
    for document in documents:
        total.append(await index_document(session, document, settings))
    return SyncCounts(
        sum(c.added for c in total), sum(c.updated for c in total), sum(c.removed for c in total)
    )


# ── Safe wrappers: saving metadata must not fail because indexing did ───────


async def schema_changed(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> None:
    await _quietly(
        functools.partial(reindex_schema, session, space_id, settings), "schema", session
    )


async def items_changed(session: AsyncSession, space_id: uuid.UUID, settings: Settings) -> None:
    await _quietly(functools.partial(reindex_items, session, space_id, settings), "items", session)


async def _quietly(action, what: str, session: AsyncSession) -> None:
    try:
        await action()
    except Exception:
        await session.rollback()
        logger.exception("Could not update the search index (%s)", what)
