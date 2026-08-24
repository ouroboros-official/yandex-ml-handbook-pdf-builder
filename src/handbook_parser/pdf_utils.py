"""PDF validation, rendering, and merging."""

import os
import re
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import pymupdf
from pypdf import PdfReader, PdfWriter

from .models import Lesson, Manifest

MIN_PDF_BYTES = 8_000
ERROR_MARKERS = ("404", "not found", "internal server error", "что-то пошло не так")


@dataclass(slots=True)
class PdfCheck:
    valid: bool
    page_count: int = 0
    size: int = 0
    text_length: int = 0
    error: str | None = None
    title_found: bool = False
    tail_found: bool | None = None
    blank_first_page: bool = False


def should_skip_pdf(check: PdfCheck, force: bool) -> bool:
    """Return whether resume logic may safely reuse an existing PDF."""
    return check.valid and not force


def _compact(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def validate_pdf(
    path: Path, expected_title: str | None = None, tail: str | None = None
) -> PdfCheck:
    """Perform cheap structural and text checks without mutating the PDF."""
    if not path.is_file():
        return PdfCheck(False, error="file does not exist")
    size = path.stat().st_size
    if size < MIN_PDF_BYTES:
        return PdfCheck(False, size=size, error=f"file is smaller than {MIN_PDF_BYTES} bytes")
    try:
        reader = PdfReader(path)
        page_count = len(reader.pages)
        if page_count < 1:
            return PdfCheck(False, size=size, error="PDF has no pages")
        first_text = _compact(reader.pages[0].extract_text() or "")
        text_parts = [first_text]
        for page in reader.pages[1:]:
            text_parts.append(_compact(page.extract_text() or ""))
        text = _compact(" ".join(text_parts))
    except Exception as error:  # pypdf surfaces several parser-specific exceptions
        return PdfCheck(False, size=size, error=f"cannot open PDF: {error}")
    title_found = not expected_title or _compact(expected_title).casefold() in text.casefold()
    source_tail_words = re.findall(r"[0-9A-Za-zА-Яа-яЁё]{3,}", (tail or "").casefold())[-12:]
    # Table cells can make Chromium/PDF extractors split a word across line breaks
    # (for example, "Инкрементальна\nя"). A character-contiguous comparison keeps
    # the probe strict to the final pages while tolerating those layout artifacts.
    pdf_tail_compact = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", "", text[-5_000:].casefold())
    tail_ratio = (
        sum(word in pdf_tail_compact for word in source_tail_words) / len(source_tail_words)
        if source_tail_words
        else 1.0
    )
    tail_found = None if not source_tail_words else tail_ratio >= 0.7
    error_page = any(marker in text[:1_500].casefold() for marker in ERROR_MARKERS)
    blank_first = len(first_text) < 20
    valid = len(text) >= 100 and title_found and not error_page and not blank_first
    if tail_found is False:
        valid = False
    reasons: list[str] = []
    if len(text) < 100:
        reasons.append("too little extractable text")
    if not title_found:
        reasons.append("expected title not found")
    if tail_found is False:
        reasons.append("source tail not found")
    if error_page:
        reasons.append("HTML error-page marker found")
    if blank_first:
        reasons.append("first page is blank")
    return PdfCheck(
        valid=valid,
        page_count=page_count,
        size=size,
        text_length=len(text),
        error="; ".join(reasons) or None,
        title_found=title_found,
        tail_found=tail_found,
        blank_first_page=blank_first,
    )


def add_metadata(source: Path, destination: Path, title: str, source_url: str) -> None:
    """Copy a Chromium PDF while adding stable metadata."""
    reader = PdfReader(source)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.add_metadata({"/Title": title, "/Subject": source_url, "/Source": source_url})
    with destination.open("wb") as stream:
        writer.write(stream)


def render_preview_pages(pdf: Path, destination: Path, prefix: str | None = None) -> list[Path]:
    """Render first, middle, and last pages to PNG for visual inspection."""
    destination.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open(pdf)
    if document.page_count == 0:
        return []
    indexes = sorted({0, document.page_count // 2, document.page_count - 1})
    stem = prefix or pdf.stem
    outputs: list[Path] = []
    matrix = pymupdf.Matrix(1.5, 1.5)
    for index in indexes:
        output = destination / f"{stem}_page-{index + 1:04d}.png"
        document.load_page(index).get_pixmap(matrix=matrix, alpha=False).save(output)
        outputs.append(output)
    document.close()
    return outputs


def page_offsets(lessons: Iterable[Lesson]) -> dict[int, int]:
    """Calculate zero-based book page offsets from manifest page counts."""
    current = 0
    offsets: dict[int, int] = {}
    for lesson in sorted(lessons, key=lambda item: item.order):
        offsets[lesson.order] = current
        current += lesson.page_count or 0
    return offsets


def merge_book(
    manifest: Manifest,
    chapters_dir: Path,
    destination: Path,
    allow_incomplete: bool = False,
) -> tuple[int, int]:
    """Merge ordered lessons and create nested chapter/lesson bookmarks."""
    selected: list[tuple[Lesson, Path, int]] = []
    missing: list[str] = []
    offset = 0
    for lesson in sorted(manifest.lessons, key=lambda item: item.order):
        path = chapters_dir / lesson.output_filename
        check = validate_pdf(path, lesson.title, lesson.source_tail)
        if not check.valid:
            missing.append(f"{lesson.lesson_number} {lesson.title}: {check.error}")
            continue
        selected.append((lesson, path, offset))
        offset += check.page_count
    if missing and not allow_incomplete:
        details = "\n".join(missing[:20])
        raise RuntimeError(
            f"Cannot merge an incomplete book ({len(missing)} missing/invalid):\n{details}"
        )
    if not selected:
        raise RuntimeError("No valid lesson PDFs are available for merging")

    writer = PdfWriter()
    for _, path, _ in selected:
        reader = PdfReader(path)
        for page in reader.pages:
            writer.add_page(page)

    parents: dict[int, object] = {}
    for lesson, _, lesson_offset in selected:
        parent = parents.get(lesson.chapter_number)
        if parent is None:
            parent = writer.add_outline_item(
                f"{lesson.chapter_number}. {lesson.chapter_title}", lesson_offset
            )
            parents[lesson.chapter_number] = parent
        writer.add_outline_item(
            f"{lesson.lesson_number}. {lesson.title}", lesson_offset, parent=parent
        )
    writer.add_metadata(
        {
            "/Title": "Yandex ML Handbook",
            "/Author": "Yandex Education",
            "/Subject": manifest.source,
            "/Source": manifest.source,
        }
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp"
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with temporary.open("wb") as stream:
            writer.write(stream)
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return len(selected), offset
