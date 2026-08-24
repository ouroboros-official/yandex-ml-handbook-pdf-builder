"""Command-line interface."""

import argparse
import json
import logging
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from pypdf import PdfReader

from .discovery import HANDBOOK_ROOT, discover, slug_from_url
from .exporter import LessonExporter, backoff_seconds
from .models import Lesson, Manifest
from .pdf_utils import merge_book, page_offsets, render_preview_pages, should_skip_pdf, validate_pdf
from .storage import atomic_write_json, load_manifest, save_manifest, write_failures

LOGGER = logging.getLogger("handbook")
DEFAULT_MANIFEST = Path("data/manifest.json")
DEFAULT_FAILURES = Path("data/failures.json")
DEFAULT_OUTPUT = Path("output")
DEFAULT_ARTIFACTS = Path("artifacts")


def _lesson_path(output: Path, lesson: Lesson) -> Path:
    return output / "chapters" / lesson.output_filename


def _find_lesson(manifest: Manifest, value: str) -> Lesson:
    slug = slug_from_url(value) if "/" in value else value
    for lesson in manifest.lessons:
        if lesson.slug == slug:
            return lesson
    raise ValueError(f"Lesson is not present in manifest: {slug}")


def _media_audit_valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    print_media = value.get("print")
    if not isinstance(print_media, dict):
        return False
    return not any(
        (
            value.get("broken"),
            print_media.get("broken"),
            print_media.get("remainingCanvas"),
            print_media.get("remainingIframe"),
        )
    )


def _export_lessons(
    manifest_path: Path,
    failures_path: Path,
    output: Path,
    artifacts: Path,
    lessons: list[Lesson],
    *,
    headed: bool,
    force: bool,
    retries: int,
    delay: float,
    media: str,
) -> tuple[int, int, int]:
    manifest = load_manifest(manifest_path)
    by_slug = {item.slug: item for item in manifest.lessons}
    selected = [by_slug[item.slug] for item in lessons]
    succeeded = failed = skipped = 0
    with LessonExporter(headed=headed, media=media) as exporter:
        for index, lesson in enumerate(selected, start=1):
            destination = _lesson_path(output, lesson)
            existing = validate_pdf(destination, lesson.title, lesson.source_tail)
            if should_skip_pdf(existing, force):
                lesson.status = "success"
                lesson.pdf_size = existing.size
                lesson.page_count = existing.page_count
                skipped += 1
                LOGGER.info("[%d/%d] skip valid %s", index, len(selected), lesson.slug)
                save_manifest(manifest_path, manifest)
                continue
            LOGGER.info("[%d/%d] export %s", index, len(selected), lesson.canonical_url)
            lesson.status = "running"
            lesson.last_error = None
            save_manifest(manifest_path, manifest)
            for local_attempt in range(1, retries + 1):
                lesson.attempts += 1
                try:
                    result = exporter.export(
                        lesson, destination, artifacts / "failures" / lesson.slug
                    )
                    lesson.status = "success"
                    lesson.last_error = None
                    lesson.exported_at = datetime.now(UTC).isoformat()
                    lesson.pdf_size = result.size
                    lesson.page_count = result.page_count
                    lesson.source_text_length = result.source_text_length
                    lesson.source_tail = result.source_tail
                    lesson.warnings = result.warnings
                    lesson.media_audit = result.media_audit
                    succeeded += 1
                    LOGGER.info(
                        "success %s: %d pages, %.1f KiB",
                        lesson.output_filename,
                        result.page_count,
                        result.size / 1024,
                    )
                    break
                except Exception as error:
                    lesson.last_error = f"{type(error).__name__}: {error}"
                    LOGGER.warning(
                        "attempt %d/%d failed for %s: %s",
                        local_attempt,
                        retries,
                        lesson.slug,
                        lesson.last_error,
                    )
                    if local_attempt < retries:
                        time.sleep(backoff_seconds(local_attempt))
            if lesson.status != "success":
                lesson.status = "failed"
                failed += 1
            save_manifest(manifest_path, manifest)
            write_failures(failures_path, manifest)
            if delay > 0 and index < len(selected):
                time.sleep(delay)
    write_failures(failures_path, manifest)
    return succeeded, failed, skipped


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="handbook", description=__doc__)
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover_parser = subparsers.add_parser("discover", help="Discover ordered public lessons")
    discover_parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    discover_parser.add_argument("--url", default=f"{HANDBOOK_ROOT}/article/about")

    def add_export_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
        command.add_argument("--failures", type=Path, default=DEFAULT_FAILURES)
        command.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
        command.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
        command.add_argument("--headed", action="store_true")
        command.add_argument("--force", action="store_true")
        command.add_argument("--retries", type=int, default=3)
        command.add_argument("--delay", type=float, default=1.0)
        command.add_argument("--media", choices=["screen", "print"], default="screen")

    one = subparsers.add_parser("export-one", help="Export one manifest lesson")
    one.add_argument("--url", required=True, help="Full article URL or slug")
    add_export_options(one)

    all_parser = subparsers.add_parser("export-all", help="Export all lessons")
    add_export_options(all_parser)
    all_parser.add_argument(
        "--resume", action="store_true", help="Document intent; valid PDFs are always skipped"
    )
    all_parser.add_argument("--limit", type=int)

    retry = subparsers.add_parser("retry-failed", help="Retry failed lessons")
    add_export_options(retry)
    retry.add_argument("--limit", type=int)

    merge = subparsers.add_parser("merge", help="Merge lessons and add bookmarks")
    merge.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    merge.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    merge.add_argument("--allow-incomplete", action="store_true")

    validate = subparsers.add_parser("validate", help="Validate PDFs and render visual samples")
    validate.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    validate.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    validate.add_argument("--artifacts", type=Path, default=DEFAULT_ARTIFACTS)
    validate.add_argument("--no-render", action="store_true")
    return parser


def _outline_count(items: list[object]) -> int:
    count = 0
    for item in items:
        if isinstance(item, list):
            count += _outline_count(item)
        else:
            count += 1
    return count


def _outline_entries(reader: PdfReader, items: list[object]) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for item in items:
        if isinstance(item, list):
            entries.extend(_outline_entries(reader, item))
            continue
        title = getattr(item, "title", None)
        if title is None:
            continue
        entries.append((str(title), reader.get_destination_page_number(item)))
    return entries


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        if args.command == "discover":
            manifest = discover(args.manifest, args.url)
            print(
                json.dumps(
                    {
                        "chapters": len({item.chapter_number for item in manifest.lessons}),
                        "lessons": len(manifest.lessons),
                        "manifest": str(args.manifest.resolve()),
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        if args.command in {"export-one", "export-all", "retry-failed"}:
            manifest = load_manifest(args.manifest)
            if args.command == "export-one":
                lessons = [_find_lesson(manifest, args.url)]
            elif args.command == "retry-failed":
                lessons = [item for item in manifest.lessons if item.status == "failed"]
                if args.limit:
                    lessons = lessons[: args.limit]
            else:
                lessons = sorted(manifest.lessons, key=lambda item: item.order)
                if args.limit:
                    lessons = lessons[: args.limit]
            result = _export_lessons(
                args.manifest,
                args.failures,
                args.output,
                args.artifacts,
                lessons,
                headed=args.headed,
                force=args.force,
                retries=max(1, args.retries),
                delay=max(0, args.delay),
                media=args.media,
            )
            print(json.dumps(dict(zip(("succeeded", "failed", "skipped"), result, strict=True))))
            return 1 if result[1] else 0

        if args.command == "merge":
            manifest = load_manifest(args.manifest)
            destination = args.output / "yandex_ml_handbook.pdf"
            lesson_count, page_count = merge_book(
                manifest,
                args.output / "chapters",
                destination,
                allow_incomplete=args.allow_incomplete,
            )
            print(
                json.dumps(
                    {
                        "lessons": lesson_count,
                        "pages": page_count,
                        "book": str(destination.resolve()),
                    }
                )
            )
            return 0

        if args.command == "validate":
            manifest = load_manifest(args.manifest)
            results: list[dict[str, object]] = []
            valid_lessons: list[Lesson] = []
            for lesson in sorted(manifest.lessons, key=lambda item: item.order):
                path = _lesson_path(args.output, lesson)
                check = validate_pdf(path, lesson.title, lesson.source_tail)
                media = lesson.media_audit if isinstance(lesson.media_audit, dict) else {}
                print_media = media.get("print") if isinstance(media.get("print"), dict) else {}
                media_valid = _media_audit_valid(media)
                lesson_valid = check.valid and media_valid
                status_matches = (lesson_valid and lesson.status == "success") or (
                    not lesson_valid and lesson.status != "success"
                )
                result = {
                    "slug": lesson.slug,
                    "order": lesson.order,
                    "path": str(path),
                    "manifest_status": lesson.status,
                    "status_matches": status_matches,
                    **asdict(check),
                    "pdf_valid": check.valid,
                    "media_audit_present": bool(media),
                    "media_valid": media_valid,
                    "media_broken": len(media.get("broken") or []),
                    "print_media_broken": len(print_media.get("broken") or []),
                }
                result["valid"] = lesson_valid
                results.append(result)
                if lesson_valid:
                    valid_lessons.append(lesson)
            book_path = args.output / "yandex_ml_handbook.pdf"
            book_result: dict[str, object] = {"exists": book_path.is_file()}
            if book_path.is_file():
                book_reader = PdfReader(book_path)
                individual_pages = sum(int(item["page_count"]) for item in results if item["valid"])
                actual_outline = _outline_entries(book_reader, book_reader.outline)
                offsets = page_offsets(valid_lessons)
                expected_outline: list[tuple[str, int]] = []
                seen_chapters: set[int] = set()
                for lesson in sorted(valid_lessons, key=lambda item: item.order):
                    offset = offsets[lesson.order]
                    if lesson.chapter_number not in seen_chapters:
                        expected_outline.append(
                            (f"{lesson.chapter_number}. {lesson.chapter_title}", offset)
                        )
                        seen_chapters.add(lesson.chapter_number)
                    expected_outline.append((f"{lesson.lesson_number}. {lesson.title}", offset))
                first_text = book_reader.pages[0].extract_text() or ""
                last_text = book_reader.pages[-1].extract_text() or ""
                metadata = book_reader.metadata or {}
                book_result.update(
                    {
                        "pages": len(book_reader.pages),
                        "expected_pages": individual_pages,
                        "page_sum_matches": len(book_reader.pages) == individual_pages,
                        "outline_items": _outline_count(book_reader.outline),
                        "outline_targets_match": actual_outline == expected_outline,
                        "first_lesson_found": manifest.lessons[0].title in first_text,
                        "last_page_has_text": len(last_text.strip()) >= 20,
                        "last_lesson_tail_found": validate_pdf(
                            _lesson_path(args.output, manifest.lessons[-1]),
                            manifest.lessons[-1].title,
                            manifest.lessons[-1].source_tail,
                        ).tail_found,
                        "metadata_title": metadata.get("/Title"),
                        "metadata_source": metadata.get("/Source"),
                    }
                )
            previews: list[str] = []
            if not args.no_render and valid_lessons:
                indexes = sorted({0, len(valid_lessons) // 2, len(valid_lessons) - 1})
                for index in indexes:
                    lesson = valid_lessons[index]
                    previews.extend(
                        str(path.resolve())
                        for path in render_preview_pages(
                            _lesson_path(args.output, lesson),
                            args.artifacts / "previews" / "representative",
                        )
                    )
                if book_path.is_file():
                    previews.extend(
                        str(path.resolve())
                        for path in render_preview_pages(
                            book_path, args.artifacts / "previews" / "book"
                        )
                    )
            report = {
                "generated_at": datetime.now(UTC).isoformat(),
                "valid": sum(bool(item["valid"]) for item in results),
                "invalid": sum(
                    not bool(item["valid"]) or not bool(item["status_matches"]) for item in results
                ),
                "lessons": results,
                "media": {
                    "audited_lessons": sum(bool(item["media_audit_present"]) for item in results),
                    "valid_lessons": sum(bool(item["media_valid"]) for item in results),
                    "source_images": sum(
                        len((lesson.media_audit or {}).get("images") or [])
                        for lesson in manifest.lessons
                    ),
                    "styled_images": sum(
                        len((lesson.media_audit or {}).get("styledImages") or [])
                        for lesson in manifest.lessons
                    ),
                    "inline_svgs": sum(
                        len((lesson.media_audit or {}).get("svgs") or [])
                        for lesson in manifest.lessons
                    ),
                    "canvas_snapshots": sum(
                        len((lesson.media_audit or {}).get("canvases") or [])
                        for lesson in manifest.lessons
                    ),
                    "iframe_snapshots_or_fallbacks": sum(
                        len((lesson.media_audit or {}).get("iframes") or [])
                        for lesson in manifest.lessons
                    ),
                    "semantic_fallbacks": sum(
                        len((lesson.media_audit or {}).get("fallbacks") or [])
                        + len((lesson.media_audit or {}).get("recovered") or [])
                        + sum(
                            item.get("status") == "semantic-fallback"
                            for item in (lesson.media_audit or {}).get("iframes") or []
                        )
                        for lesson in manifest.lessons
                    ),
                    "broken_assets": sum(
                        int(item["media_broken"]) + int(item["print_media_broken"])
                        for item in results
                    ),
                },
                "book": book_result,
                "previews": previews,
            }
            report_path = args.artifacts / "validation_report.json"
            atomic_write_json(report_path, report)
            print(
                json.dumps(
                    {key: report[key] for key in ("valid", "invalid", "media", "book")},
                    ensure_ascii=False,
                )
            )
            return 1 if report["invalid"] else 0
    except Exception as error:
        LOGGER.error("%s: %s", type(error).__name__, error)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
