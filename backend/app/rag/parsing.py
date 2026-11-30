"""Turning a document into Markdown (headings and tables kept), whatever its format.

Markdown and plain text are read as they are. PDF, Word, PowerPoint, Excel and HTML go through
the converter chosen by DOCUMENT_PARSER. Pictures are read with OCR (see `ocr.py`): scanned PDF
pages, the labels of charts on a page, and image files. Blocking: call from a worker thread.
"""

import logging
import multiprocessing
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.errors import AppError
from app.rag import ocr
from app.rag.ocr import OcrOptions

logger = logging.getLogger(__name__)

TEXT_TYPES = {".md", ".markdown", ".txt"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
CONVERTED_TYPES = {".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm"}
DOCUMENT_TYPES = TEXT_TYPES | CONVERTED_TYPES | IMAGE_TYPES

# A page with less text than this and a picture over it is a scan. One with more text but a big
# picture (a chart, a diagram) has its picture read too, for the words and numbers in it.
MIN_PAGE_CHARS = 40
SCAN_PICTURE_SHARE = 0.10
FIGURE_PICTURE_SHARE = 0.15


class ParseError(AppError):
    status_code = 400
    code = "document_unreadable"


SLIDE = re.compile(r"<!--\s*Slide number:\s*(\d+)\s*-->")
NOT_WORD = re.compile(r"\W+")


@dataclass(frozen=True, slots=True)
class Page:
    """A stretch of a document that has its own number: a page of a PDF, a slide of a deck.
    `number` is None for formats that have no fixed pages (Word, HTML, text). `ocr` is set when
    the text (or part of it) was read from a picture, so it may hold mistakes."""

    number: int | None
    markdown: str
    ocr: bool = False


@dataclass(frozen=True, slots=True)
class Reading:
    """What was read from a document: its pages, and the pages that are pictures nothing could be
    read from (OCR turned off, not installed, over the limit, or an empty result)."""

    pages: list[Page]
    unread: list[int]


class Progress:
    """Where the reading of one document has got to. The worker thread that reads it writes this;
    the server looks at it now and then to tell the person. A stage is 'reading' (the pages),
    'pictures' (the pages that need OCR) or 'indexing'; `total` is None when it has no steps to
    count. A PDF page is read twice (for tables, then for text), so its steps are counted in
    halves: `per_item` of them make one page."""

    def __init__(self) -> None:
        self.stage: str | None = None
        self.total: int | None = None
        self.started: datetime | None = None
        self._steps = 0
        self._per_item = 1
        self._shared: Any = None  # a counter shared with other processes, when they do the work

    def begin(
        self, stage: str, total: int | None = None, per_item: int = 1, shared: Any = None
    ) -> None:
        self._steps, self._per_item, self._shared = 0, per_item, shared
        self.total, self.started = total, datetime.now(UTC)
        self.stage = stage  # last, so a reader that sees the new stage finds the rest in place

    def step(self) -> None:
        self._steps += 1

    @property
    def done(self) -> int:
        steps = self._shared.value if self._shared is not None else self._steps
        done = steps // self._per_item
        return done if self.total is None else min(done, self.total)

    def snapshot(self) -> tuple[str | None, int, int | None, datetime | None]:
        return self.stage, self.done, self.total, self.started


def parse_document(path: Path, parser: str = "markitdown", name: str | None = None) -> str:
    """`name` is what to call the file in error messages (the stored file has a random name)."""
    return "\n\n".join(page.markdown for page in parse_pages(path, parser, name))


def parse_pages(path: Path, parser: str = "markitdown", name: str | None = None) -> list[Page]:
    """The document's pages without OCR; see `read_document` for the full reading."""
    return read_document(path, parser, name, OcrOptions(enabled=False)).pages


def read_document(
    path: Path,
    parser: str = "markitdown",
    name: str | None = None,
    options: OcrOptions | None = None,
    progress: Progress | None = None,
) -> Reading:
    """The document as Markdown, one entry per page or slide where the format has them, so an
    answer can say where in the file a passage came from. Blocking: call from a worker thread.
    `progress`, when given, is kept up to date as the reading goes on."""
    name = name or path.name
    options = options or OcrOptions()
    extension = path.suffix.lower()
    if progress is not None:
        progress.begin("reading")
    unread: list[int] = []
    pages: list[Page]
    if extension in TEXT_TYPES:
        pages = [Page(None, path.read_text(encoding="utf-8", errors="replace"))]
    elif extension in IMAGE_TYPES:
        pages = _picture(path, name, options)
    elif extension in CONVERTED_TYPES:
        try:
            if parser != "docling" and extension == ".pdf":
                pages, unread = _pdf_pages(path, options, progress)
            else:
                pages = _convert(path, parser)
        except ParseError:
            raise
        except Exception as exc:
            first = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:300]
            raise ParseError(f"Could not read {name}: {first}") from None
    else:
        raise ParseError(f"This file type can't be read: {extension or 'no extension'}.")
    pages = [p for p in pages if p.markdown.strip()]
    if not pages:
        raise ParseError(_nothing_found(name, options))
    return Reading(pages, unread)


def _nothing_found(name: str, options: OcrOptions) -> str:
    if not options.enabled:
        return (
            f"No text was found in {name}. It looks like a scan, and reading pictures (OCR) is "
            "turned off: ask an administrator to set DOCUMENT_OCR=true."
        )
    if not ocr.available():
        return (
            f"No text was found in {name}. It looks like a scan, and the OCR engine could not "
            "start: ask an administrator to install rapidocr-onnxruntime."
        )
    return f"No text was found in {name}, even after reading its pictures."


def _convert(path: Path, parser: str) -> list[Page]:
    if parser == "docling":
        try:
            from docling.document_converter import DocumentConverter  # type: ignore[import-not-found]
        except ImportError:
            raise ParseError(
                "DOCUMENT_PARSER is 'docling' but Docling is not installed (pip install docling)."
            ) from None
        return [Page(None, DocumentConverter().convert(str(path)).document.export_to_markdown())]

    from markitdown import MarkItDown

    markdown = MarkItDown().convert(str(path)).text_content
    if path.suffix.lower() == ".pptx":
        return _slides(markdown)
    return [Page(None, markdown)]


# ── Pictures ─────────────────────────────────────────────────────────────────


def _picture(path: Path, name: str, options: OcrOptions) -> list[Page]:
    """A photo or scan saved as an image file: one page, all of it read by OCR."""
    if not options.enabled:
        raise ParseError(
            f"{name} is a picture, and reading pictures (OCR) is turned off: ask an "
            "administrator to set DOCUMENT_OCR=true."
        )
    if not ocr.available():
        raise ParseError(
            f"{name} is a picture, and the OCR engine could not start: ask an administrator to "
            "install rapidocr-onnxruntime."
        )
    text = ocr.read_image_file(path)
    if not text.strip():
        raise ParseError(f"No text could be read in {name}.")
    return [Page(1, text.strip(), ocr=True)]


# ── PDF ──────────────────────────────────────────────────────────────────────


def _picture_kind(text: str, share: float) -> tuple[bool, bool]:
    """(scanned, figure) for a page with this text and this much of it covered by pictures."""
    scanned = len(text) < MIN_PAGE_CHARS and share >= SCAN_PICTURE_SHARE
    return scanned, not scanned and share >= FIGURE_PICTURE_SHARE


def _pdf_pages(
    path: Path, options: OcrOptions, progress: Progress | None = None
) -> tuple[list[Page], list[int]]:
    """One entry per page, with the page's own number (blank pages are skipped, not renumbered).
    Pages that look like forms or tables are read the way MarkItDown reads them (rows kept
    together); the rest are read as plain text, which spaces prose better. A scanned page is read
    with OCR; a page with a big picture on it also has the words in the picture added."""
    can_read_pictures = options.enabled and options.max_pages > 0 and ocr.available()
    budget = options.max_pages if can_read_pictures else 0
    pages: list[Page] = []
    unread: list[int] = []
    scan = [
        (number, (plain if form is None else form).strip(), share)
        for number, form, plain, share in _scan_pdf(path, progress)
    ]
    if progress is not None and budget > 0:
        wanted = sum(any(_picture_kind(text, share)) for _, text, share in scan)
        if wanted:
            progress.begin("pictures", min(wanted, budget))
    for number, text, share in scan:
        scanned, figure = _picture_kind(text, share)
        from_picture = ""
        if (scanned or figure) and budget > 0:
            budget -= 1
            from_picture = _read_pdf_page(path, number - 1)
            if progress is not None:
                progress.step()
        if scanned:
            text = f"{text}\n\n{from_picture}".strip() if text else from_picture
            if not from_picture:
                unread.append(number)
            if text:
                pages.append(Page(number, text, ocr=bool(from_picture)))
        elif figure and from_picture:
            extra = _new_lines(text, from_picture)
            pages.append(Page(number, f"{text}\n\n{extra}".strip(), ocr=bool(extra)))
        elif text:
            pages.append(Page(number, text))
    return pages, unread


def _read_pdf_page(path: Path, index: int) -> str:
    """The text of one page read from its picture; empty when it could not be (never raises:
    one bad page must not lose the rest of the document)."""
    try:
        return ocr.read_image(ocr.render_pdf_page(path, index)).strip()
    except Exception:
        logger.warning("OCR failed on page %d of a document", index + 1, exc_info=True)
        return ""


def _new_lines(text: str, from_picture: str) -> str:
    """The lines of a picture's text that the page's own text does not already say."""
    known = NOT_WORD.sub(" ", text.lower())
    fresh = []
    for line in from_picture.splitlines():
        plain = NOT_WORD.sub(" ", line.lower()).strip()
        if plain and plain not in known:
            fresh.append(line.strip())
    return "\n".join(fresh)


def _picture_share(layout: object) -> float:
    """How much of the page its pictures cover (0 to 1)."""
    from pdfminer.layout import LTFigure, LTImage

    area = float(getattr(layout, "width", 0) * getattr(layout, "height", 0)) or 1.0
    covered = 0.0

    def walk(items: object) -> None:
        nonlocal covered
        for element in items:  # type: ignore[attr-defined]
            if isinstance(element, LTImage):
                covered += max(element.width, 0.0) * max(element.height, 0.0)
            elif isinstance(element, LTFigure):
                walk(element)

    walk(layout)
    return min(1.0, covered / area)


def _table_pages(
    path: Path, first: int = 1, last: int | None = None, tick: Callable[[], None] | None = None
) -> dict[int, str]:
    """Page number -> Markdown, for the pages MarkItDown reads as forms or tables (pages `first`
    to `last`, counting from 1; to the end when `last` is None). `tick` is called per page."""
    try:
        import pdfplumber
        from markitdown.converters._pdf_converter import _extract_form_content_from_words
    except ImportError:
        return {}
    found: dict[int, str] = {}
    try:
        with pdfplumber.open(str(path)) as pdf:
            for number, page in enumerate(pdf.pages, start=1):
                if number < first or (last is not None and number > last):
                    continue
                content = _extract_form_content_from_words(page)
                if content is not None:
                    found[number] = content
                page.close()
                if tick is not None:
                    tick()
    except Exception:
        return {}
    return found


# Reading a page's layout is slow (minutes for a book-sized PDF) and each page is independent, so
# a long PDF is split into page ranges that separate processes read at the same time.
PARALLEL_MIN_PAGES = 40
PARSE_WORKERS = max(1, min(4, (os.cpu_count() or 2) - 1))
_parse_lock = threading.Lock()  # one long PDF at a time, so several uploads do not fight for cores


_shared_steps: Any = None  # in a worker process: the counter all the workers add their pages to


def _use_shared_steps(counter: Any) -> None:
    global _shared_steps
    _shared_steps = counter


def _count_shared_step() -> None:
    with _shared_steps.get_lock():
        _shared_steps.value += 1


def _scan_in_worker(path: str, first: int, last: int) -> list[tuple[int, str | None, str, float]]:
    return _scan_range(path, first, last, _count_shared_step)


def _scan_range(
    path: str, first: int, last: int | None, tick: Callable[[], None] | None = None
) -> list[tuple[int, str | None, str, float]]:
    """For each page from `first` to `last` (counting from 1; to the end when `last` is None):
    (number, Markdown if it is a form or table page else None, its plain text, picture share).
    Runs in a worker process, so it takes and returns plain values. `tick` is called once per
    page for each of the two readings (tables, then text)."""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LTTextContainer

    tables = _table_pages(Path(path), first, last, tick)
    numbers = None if last is None else range(first - 1, last)
    found = []
    pages = extract_pages(path, page_numbers=numbers, maxpages=last or 0)
    for number, layout in enumerate(pages, start=first):
        plain = "".join(
            element.get_text() for element in layout if isinstance(element, LTTextContainer)
        )
        found.append((number, tables.get(number), plain, _picture_share(layout)))
        if tick is not None:
            tick()
    return found


def _page_count(path: Path) -> int:
    import pypdfium2

    document = pypdfium2.PdfDocument(str(path))
    try:
        return len(document)
    finally:
        document.close()


def _scan_pdf(
    path: Path, progress: Progress | None = None
) -> list[tuple[int, str | None, str, float]]:
    """`_scan_range` over the whole file: one process for a short PDF, several for a long one.
    `progress`, when given, counts the pages as they are read (two steps per page)."""
    try:
        count = _page_count(path)
    except Exception:
        count = 0

    def alone() -> list[tuple[int, str | None, str, float]]:
        if progress is not None:
            progress.begin("reading", count or None, per_item=2)
        return _scan_range(str(path), 1, None, progress.step if progress is not None else None)

    if PARSE_WORKERS < 2 or count < PARALLEL_MIN_PAGES:
        return alone()
    step = -(-count // PARSE_WORKERS)  # one range each: opening a big file costs seconds per range
    ranges = [(first, min(first + step - 1, count)) for first in range(1, count + 1, step)]
    context = multiprocessing.get_context("spawn")
    counter = context.Value("i", 0)
    try:
        with (
            _parse_lock,
            ProcessPoolExecutor(
                PARSE_WORKERS,
                mp_context=context,
                initializer=_use_shared_steps,
                initargs=(counter,),
            ) as pool,
        ):
            if progress is not None:
                progress.begin("reading", count, per_item=2, shared=counter)
            futures = [
                pool.submit(_scan_in_worker, str(path), first, last) for first, last in ranges
            ]
            return [page for future in futures for page in future.result()]
    except Exception:
        logger.warning(
            "Reading the PDF in parallel failed; reading it in one process", exc_info=True
        )
        return alone()


def _slides(markdown: str) -> list[Page]:
    """A deck as one page per slide, from the slide markers the converter writes."""
    parts = SLIDE.split(markdown)
    if len(parts) < 3:
        return [Page(None, markdown)]
    pages = [Page(None, parts[0])] if parts[0].strip() else []
    for number, body in zip(parts[1::2], parts[2::2], strict=True):
        pages.append(Page(int(number), body))
    return pages
