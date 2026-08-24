"""Discover the ordered Handbook structure from the public Next.js Flight payload."""

import json
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .models import Lesson, Manifest
from .storage import save_manifest

HANDBOOK_ROOT = "https://education.yandex.ru/handbook/ml"
DEFAULT_DISCOVERY_URL = f"{HANDBOOK_ROOT}/article/about"
ARTICLE_PREFIX = "/handbook/ml/article/"


class _ScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.in_script = False
        self.parts: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.in_script = True
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.in_script:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self.in_script:
            self.scripts.append("".join(self.parts))
            self.in_script = False
            self.parts = []


def normalize_url(url: str) -> str:
    """Normalize known Handbook hosts, strip query/fragment, and remove trailing slash."""
    raw = url.strip()
    if "://" not in raw:
        raw = f"{HANDBOOK_ROOT}/article/{raw.strip('/')}"
    parsed = urlsplit(raw)
    host = parsed.netloc.lower()
    if host in {"academy.yandex.ru", "education.yandex.ru"}:
        host = "education.yandex.ru"
    path = re.sub(r"/+", "/", parsed.path).rstrip("/")
    return urlunsplit(("https", host, path, "", ""))


def slug_from_url(url: str) -> str:
    path = urlsplit(normalize_url(url)).path
    marker = f"{ARTICLE_PREFIX}"
    if marker not in path:
        raise ValueError(f"Not a Yandex ML Handbook article URL: {url}")
    slug = path.split(marker, 1)[1].strip("/")
    if not slug:
        raise ValueError(f"Article slug is empty: {url}")
    return slug


def output_filename(lesson_number: str, slug: str) -> str:
    """Create a deterministic filename such as 08.06_yazykovye-modeli.pdf."""
    numeric_parts = re.findall(r"\d+", lesson_number)
    prefix = ".".join(f"{int(part):02d}" for part in numeric_parts[:2])
    if not prefix:
        prefix = "00.00"
    safe_slug = re.sub(r"[^0-9A-Za-zА-Яа-яЁё()_-]+", "-", slug).strip("-_")
    return f"{prefix}_{safe_slug}.pdf"


def _decode_flight_scripts(html: str) -> str:
    parser = _ScriptParser()
    parser.feed(html)
    decoded: list[str] = []
    prefix = "self.__next_f.push("
    for script in parser.scripts:
        start = script.find(prefix)
        if start < 0:
            continue
        expression = script[start + len(prefix) :].strip()
        if expression.endswith(")"):
            expression = expression[:-1]
        try:
            payload = json.loads(expression)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], str):
            decoded.append(payload[1])
    return "\n".join(decoded)


def _extract_balanced_array(text: str, start: int) -> str:
    if start >= len(text) or text[start] != "[":
        raise ValueError("Expected an array at the requested offset")
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise ValueError("Unterminated chapters array in Next.js payload")


def extract_chapters(html: str) -> list[dict[str, Any]]:
    """Extract the complete chapters array from decoded Next.js Flight data."""
    flight = _decode_flight_scripts(html)
    marker = '"chapters":['
    marker_index = flight.find(marker)
    if marker_index < 0:
        raise ValueError("The public Next.js payload does not contain a chapters array")
    array_start = marker_index + len('"chapters":')
    return json.loads(_extract_balanced_array(flight, array_start))


def build_manifest(chapters: list[dict[str, Any]]) -> Manifest:
    lessons: list[Lesson] = []
    seen: set[str] = set()
    order = 0
    for chapter_position, chapter in enumerate(chapters, start=1):
        raw_chapter_name = str(chapter.get("Name") or f"{chapter_position}. Untitled")
        match = re.match(r"\s*(\d+)\.\s*(.*)", raw_chapter_name)
        chapter_number = int(match.group(1)) if match else chapter_position
        chapter_title = match.group(2).strip() if match else raw_chapter_name.strip()
        for article in chapter.get("Articles") or []:
            slug = str(article.get("Slug") or "").strip()
            if not slug:
                continue
            canonical = normalize_url(f"{HANDBOOK_ROOT}/article/{slug}")
            if canonical in seen:
                continue
            seen.add(canonical)
            order += 1
            number = str(article.get("numberInCourse") or f"{chapter_number}.{order}")
            title = str(article.get("Title") or article.get("Name") or slug).strip()
            lessons.append(
                Lesson(
                    source_url=canonical,
                    canonical_url=canonical,
                    slug=slug,
                    title=title,
                    chapter_number=chapter_number,
                    chapter_title=chapter_title,
                    lesson_number=number,
                    order=order,
                    output_filename=output_filename(number, slug),
                )
            )
    return Manifest(
        source=HANDBOOK_ROOT,
        generated_at=datetime.now(UTC).isoformat(),
        discovery_method="public Next.js Flight hydration payload",
        lessons=lessons,
    )


def discover(output: Path, url: str = DEFAULT_DISCOVERY_URL, timeout: float = 45) -> Manifest:
    """Download one public lesson and persist its embedded complete course structure."""
    headers = {"User-Agent": "YandexMLHandbookPersonalPDF/0.1 (+local study tool)"}
    with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as client:
        response = client.get(url)
        response.raise_for_status()
    chapters = extract_chapters(response.text)
    manifest = build_manifest(chapters)
    if not manifest.lessons:
        raise ValueError("Discovery produced no lessons")
    save_manifest(output, manifest)
    return manifest
