from pathlib import Path

import pymupdf
from pypdf import PdfReader, PdfWriter

from handbook_parser.models import Lesson, Manifest
from handbook_parser.pdf_utils import (
    merge_book,
    page_offsets,
    should_skip_pdf,
    validate_pdf,
)


def lesson(order: int, pages: int = 1, chapter: int = 1) -> Lesson:
    return Lesson(
        source_url=f"https://example.test/{order}",
        canonical_url=f"https://example.test/{order}",
        slug=f"lesson-{order}",
        title=f"Lesson {order}",
        chapter_number=chapter,
        chapter_title=f"Chapter {chapter}",
        lesson_number=f"{chapter}.{order}",
        order=order,
        output_filename=f"{order:02d}.pdf",
        page_count=pages,
    )


def test_page_offsets() -> None:
    assert page_offsets([lesson(2, 3), lesson(1, 2)]) == {1: 0, 2: 2}


def test_invalid_missing_pdf(tmp_path: Path) -> None:
    assert not validate_pdf(tmp_path / "missing.pdf").valid


def test_valid_pdf_and_resume_gate(tmp_path: Path) -> None:
    path = tmp_path / "valid.pdf"
    document = pymupdf.open()
    for index in range(20):
        page = document.new_page()
        text = f"Expected Title page {index} " + ("meaningful lesson content " * 12)
        page.insert_textbox(pymupdf.Rect(50, 50, 540, 780), text, fontsize=12)
    document.save(path)
    document.close()
    check = validate_pdf(path, "Expected Title")
    assert check.valid
    assert should_skip_pdf(check, force=False)
    assert not should_skip_pdf(check, force=True)


def test_merge_small_pdfs(tmp_path: Path) -> None:
    chapters = tmp_path / "chapters"
    chapters.mkdir()
    lessons = [lesson(1, chapter=1), lesson(2, chapter=2)]
    for item in lessons:
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        with (chapters / item.output_filename).open("wb") as stream:
            writer.write(stream)
    # Structural test bypasses content validation by supplying valid generated text PDFs
    # through a local patch of the minimum validator contract.
    from handbook_parser import pdf_utils

    original = pdf_utils.validate_pdf
    pdf_utils.validate_pdf = lambda path, *args: type(
        "Check", (), {"valid": True, "page_count": 1, "error": None}
    )()
    try:
        manifest = Manifest("https://example.test", "now", "test", lessons)
        destination = tmp_path / "book.pdf"
        count, pages = merge_book(manifest, chapters, destination)
    finally:
        pdf_utils.validate_pdf = original
    assert (count, pages) == (2, 2)
    reader = PdfReader(destination)
    assert len(reader.pages) == 2
    assert len(reader.outline) >= 2
