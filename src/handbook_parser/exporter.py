"""Playwright-based lesson export with explicit readiness checks."""

import os
import random
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from .models import Lesson
from .pdf_utils import add_metadata, validate_pdf

CONTENT_SELECTOR = "#wysiwyg-client-content"
CONFIRMED_PROMO_SELECTORS = ("#inline-hanbook-community-banner",)
LEGACY_IMAGE_FALLBACKS = {
    "/1_d6deb4a9a1.svg": "⚀",
    "/Dice_2_b_svg_6c29bed6c9.png": "⚁",
    "/Dice_3_b_svg_08ff3a5f26.png": "⚂",
    "/Dice_4_b_svg_e5bfd0baa3.png": "⚃",
    "/Dice_5_b_svg_55095e524d.png": "⚄",
    "/2_a00a98e5e6.svg": "⚅",
}

PRINT_CSS = r"""
@page { size: A4; margin: 14mm 13mm 15mm; }
html, body { background: #fff !important; }
body { margin: 0 !important; min-width: 0 !important; }
*, *::before, *::after {
  box-sizing: border-box;
  -webkit-print-color-adjust: exact !important;
  print-color-adjust: exact !important;
}
#handbook-print-root {
  width: 100%;
  max-width: 900px;
  margin: 0 auto;
  padding: 0;
  color: #111;
}
.handbook-print-header {
  display: block !important;
  position: relative !important;
  inset: auto !important;
  float: none !important;
  width: 100% !important;
  max-width: 100% !important;
  margin: 0 0 28px !important;
  padding: 0 0 12px !important;
  border-bottom: 1px solid #ddd;
}
.handbook-print-title {
  display: block !important;
  position: static !important;
  width: 100% !important;
  max-width: 100% !important;
  margin: 0 0 8px !important;
  font-size: 28px;
  line-height: 1.18;
  overflow-wrap: anywhere;
}
.handbook-print-source {
  display: block !important;
  position: static !important;
  width: 100% !important;
  max-width: 100% !important;
  margin: 0 !important;
  font-size: 10px;
  line-height: 1.35;
  overflow-wrap: anywhere;
  word-break: break-all;
}
.handbook-media-fallback { break-inside: avoid-page; padding: 8px 0; font-size: 12px; }
#wysiwyg-client-content {
  max-width: 100% !important;
  width: 100% !important;
  margin: 0 !important;
  padding: 0 !important;
}
img, svg, video { max-width: 100% !important; height: auto !important; object-fit: contain; }
canvas { max-width: 100% !important; height: auto !important; }
table { max-width: 100% !important; width: 100% !important; table-layout: auto; }
td, th { overflow-wrap: anywhere; }
pre {
  max-width: 100% !important;
  white-space: pre-wrap !important;
  overflow-wrap: anywhere;
  word-break: break-word;
}
code { overflow-wrap: anywhere; word-break: break-word; }
p, li, blockquote { orphans: 3; widows: 3; }
h1, h2, h3, h4, h5, h6 { break-after: avoid-page; page-break-after: avoid; }
figure, table, pre, blockquote { break-inside: avoid-page; page-break-inside: avoid; }
a { color: inherit; text-decoration-color: currentColor; }
"""


@dataclass(slots=True)
class ExportResult:
    path: Path
    page_count: int
    size: int
    source_text_length: int
    source_tail: str
    warnings: list[str]


def _compact(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


class LessonExporter:
    """Reuse one Chromium process while isolating each lesson in a fresh page."""

    def __init__(
        self,
        *,
        headed: bool = False,
        timeout_ms: int = 60_000,
        media: str = "screen",
    ) -> None:
        if media not in {"screen", "print"}:
            raise ValueError("media must be 'screen' or 'print'")
        self.headed = headed
        self.timeout_ms = timeout_ms
        self.media = media
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    def __enter__(self) -> "LessonExporter":
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=not self.headed)
        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 1100},
            device_scale_factor=1,
            locale="ru-RU",
        )
        self._context.set_default_timeout(self.timeout_ms)
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    def _ready(self, page: Page) -> tuple[dict[str, Any], list[str]]:
        page.locator(CONTENT_SELECTOR).wait_for(state="visible", timeout=self.timeout_ms)
        page.wait_for_function(
            """selector => {
                const element = document.querySelector(selector);
                const title = document.querySelector('meta[property="og:title"]')?.content
                    || document.title;
                return element && element.innerText.trim().length > 200 && title.trim().length > 0;
            }""",
            arg=CONTENT_SELECTOR,
            timeout=self.timeout_ms,
        )

        details_opened = page.locator(CONTENT_SELECTOR).evaluate(
            """element => {
                const details = [...element.querySelectorAll('details')];
                details.forEach(item => { item.open = true; });
                return details.length;
            }"""
        )

        page.evaluate(
            """async selector => {
                const element = document.querySelector(selector);
                const step = Math.max(450, Math.floor(window.innerHeight * 0.75));
                const bottom = Math.max(document.body.scrollHeight, element?.scrollHeight || 0);
                for (let y = 0; y <= bottom; y += step) {
                    window.scrollTo(0, y);
                    await new Promise(resolve => setTimeout(resolve, 140));
                }
                window.scrollTo(0, bottom);
                await new Promise(resolve => setTimeout(resolve, 500));
            }""",
            CONTENT_SELECTOR,
        )

        stable = 0
        previous: tuple[int, int, int] | None = None
        deadline = time.monotonic() + self.timeout_ms / 1000
        snapshot: dict[str, Any] = {}
        while time.monotonic() < deadline and stable < 3:
            snapshot = page.locator(CONTENT_SELECTOR).evaluate(
                """element => ({
                    textLength: element.innerText.trim().length,
                    nodeCount: element.querySelectorAll('*').length,
                    imageCount: element.querySelectorAll('img').length,
                    title: document.querySelector('meta[property="og:title"]')?.content
                        || document.title,
                    text: element.innerText,
                })"""
            )
            current = (snapshot["textLength"], snapshot["nodeCount"], snapshot["imageCount"])
            stable = stable + 1 if current == previous else 0
            previous = current
            if stable < 3:
                page.wait_for_timeout(500)
        if stable < 3:
            raise TimeoutError(f"Content did not stabilize: last snapshot={previous}")

        page.evaluate("() => document.fonts?.ready || Promise.resolve()")
        image_result = page.locator(CONTENT_SELECTOR).evaluate(
            """async (element, options) => {
                const images = [...element.querySelectorAll('img')]
                    .filter(img => img.width > 1 || img.height > 1)
                    .filter(img => !options.promoSelectors.some(selector => img.closest(selector)));
                await Promise.all(images.map(img => {
                    if (img.complete) return Promise.resolve();
                    return new Promise(resolve => {
                        img.addEventListener('load', resolve, {once: true});
                        img.addEventListener('error', resolve, {once: true});
                        setTimeout(resolve, 12000);
                    });
                }));
                let fallbackCount = 0;
                const states = [];
                for (const img of images) {
                    const src = img.currentSrc || img.src;
                    const fallback = Object.entries(options.fallbacks)
                        .find(([suffix]) => src.includes(suffix));
                    if (img.complete && !img.naturalWidth && fallback) {
                        const replacement = document.createElement('span');
                        replacement.className = 'handbook-image-fallback';
                        replacement.textContent = fallback[1];
                        replacement.setAttribute('aria-label', `Грань кубика ${fallback[1]}`);
                        replacement.style.fontSize = '32px';
                        replacement.style.lineHeight = '1';
                        img.replaceWith(replacement);
                        fallbackCount += 1;
                    } else {
                        states.push({
                            src,
                            complete: img.complete,
                            naturalWidth: img.naturalWidth,
                            naturalHeight: img.naturalHeight,
                        });
                    }
                }
                return {states, fallbackCount};
            }""",
            {
                "promoSelectors": list(CONFIRMED_PROMO_SELECTORS),
                "fallbacks": LEGACY_IMAGE_FALLBACKS,
            },
        )
        image_state = image_result["states"]
        broken = [item for item in image_state if not item["complete"] or not item["naturalWidth"]]
        if broken:
            raise RuntimeError(f"{len(broken)} significant images failed to load: {broken[:3]}")

        loading_count = page.locator(CONTENT_SELECTOR).evaluate(
            """element => [...element.querySelectorAll(
                `[aria-busy="true"], [role="progressbar"],
                 [class*="loader" i], [class*="loading" i]`
            )].filter(node => {
                const style = getComputedStyle(node);
                return style.display !== 'none'
                    && style.visibility !== 'hidden'
                    && node.offsetParent !== null;
            }).length"""
        )
        if loading_count:
            raise RuntimeError(f"{loading_count} active loading indicators remain inside lesson")

        special = page.locator(CONTENT_SELECTOR).evaluate(
            """element => ({
                canvas: element.querySelectorAll('canvas').length,
                iframe: element.querySelectorAll('iframe').length,
                svg: element.querySelectorAll('svg').length,
                tables: element.querySelectorAll('table').length,
                pre: element.querySelectorAll('pre').length,
            })"""
        )
        warnings: list[str] = []
        if image_result["fallbackCount"]:
            warnings.append(
                f"replaced {image_result['fallbackCount']} unavailable legacy dice images"
            )
        if details_opened:
            warnings.append(f"expanded {details_opened} educational details blocks")
        if special["iframe"]:
            warnings.append(f"lesson contains {special['iframe']} iframe elements")
        snapshot["special"] = special
        return snapshot, warnings

    def _prepare_print_dom(self, page: Page, title: str, source_url: str) -> list[str]:
        canvas_failures = page.locator(CONTENT_SELECTOR).evaluate(
            """element => {
                let failures = 0;
                for (const canvas of [...element.querySelectorAll('canvas')]) {
                    try {
                        const image = document.createElement('img');
                        image.src = canvas.toDataURL('image/png');
                        image.width = canvas.width;
                        image.height = canvas.height;
                        image.alt = canvas.getAttribute('aria-label')
                            || 'Interactive illustration snapshot';
                        canvas.replaceWith(image);
                    } catch (_) { failures += 1; }
                }
                return failures;
            }"""
        )
        warnings = (
            [f"could not snapshot {canvas_failures} canvas elements"] if canvas_failures else []
        )
        page.evaluate(
            """({selector, title, sourceUrl, promoSelectors}) => {
                const source = document.querySelector(selector);
                if (!source) throw new Error('Lesson content element was not found');
                const content = source.cloneNode(true);
                for (const promoSelector of promoSelectors) {
                    content.querySelectorAll(promoSelector).forEach(node => node.remove());
                }
                for (const audio of [...content.querySelectorAll('audio')]) {
                    const fallback = document.createElement('p');
                    fallback.className = 'handbook-media-fallback';
                    const link = document.createElement('a');
                    const source = audio.querySelector('source');
                    const rawUrl = audio.getAttribute('src') || source?.getAttribute('src');
                    if (rawUrl) {
                        link.href = new URL(rawUrl, document.baseURI).href;
                        link.textContent = audio.getAttribute('aria-label')
                            || audio.getAttribute('title')
                            || 'Аудиоматериал';
                        fallback.append(link);
                    } else {
                        fallback.textContent = 'Аудиоматериал (URL не указан)';
                    }
                    audio.replaceWith(fallback);
                }
                for (const video of [...content.querySelectorAll('video')]) {
                    const fallback = document.createElement('figure');
                    fallback.className = 'handbook-media-fallback';
                    const poster = video.getAttribute('poster');
                    if (poster) {
                        const image = document.createElement('img');
                        image.src = new URL(poster, document.baseURI).href;
                        image.alt = video.getAttribute('aria-label') || 'Видеоматериал';
                        fallback.append(image);
                    }
                    const source = video.querySelector('source');
                    const rawUrl = video.getAttribute('src') || source?.getAttribute('src');
                    if (rawUrl) {
                        const link = document.createElement('a');
                        link.href = new URL(rawUrl, document.baseURI).href;
                        link.textContent = video.getAttribute('title') || 'Открыть видеоматериал';
                        fallback.append(link);
                    }
                    video.replaceWith(fallback);
                }
                const root = document.createElement('main');
                root.id = 'handbook-print-root';
                const header = document.createElement('header');
                header.className = 'handbook-print-header';
                const heading = document.createElement('h1');
                heading.className = 'handbook-print-title';
                heading.textContent = title;
                const sourceLine = document.createElement('p');
                sourceLine.className = 'handbook-print-source';
                const link = document.createElement('a');
                link.href = sourceUrl;
                link.textContent = sourceUrl;
                sourceLine.append('Источник: ', link);
                header.append(heading, sourceLine);
                root.append(header, content);
                document.body.replaceChildren(root);
                document.documentElement.scrollTop = 0;
                document.body.scrollTop = 0;
            }""",
            {
                "selector": CONTENT_SELECTOR,
                "title": title,
                "sourceUrl": source_url,
                "promoSelectors": list(CONFIRMED_PROMO_SELECTORS),
            },
        )
        try:
            page.add_style_tag(content=PRINT_CSS)
        except Exception:
            # Chromium can surface a pre-existing CSP media violation from a removed
            # audio element while add_style_tag is resolving. Continue only when the
            # requested print stylesheet is demonstrably present in the document.
            style_installed = page.locator("style").evaluate_all(
                "styles => styles.some(style => style.textContent.includes('#handbook-print-root'))"
            )
            if not style_installed:
                raise
        page.emulate_media(media=self.media)
        return warnings

    def export(self, lesson: Lesson, destination: Path, artifacts_dir: Path) -> ExportResult:
        if not self._context:
            raise RuntimeError("LessonExporter must be used as a context manager")
        destination.parent.mkdir(parents=True, exist_ok=True)
        page = self._context.new_page()
        page.set_default_navigation_timeout(self.timeout_ms)
        try:
            page.goto(lesson.canonical_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            snapshot, warnings = self._ready(page)
            title = _compact(str(snapshot["title"]))
            source_text = _compact(
                page.locator(CONTENT_SELECTOR).evaluate(
                    """(element, promoSelectors) => {
                        const promos = promoSelectors.flatMap(
                            selector => [...element.querySelectorAll(selector)]
                        );
                        const displays = promos.map(node => node.style.display);
                        promos.forEach(node => { node.style.display = 'none'; });
                        const text = element.innerText;
                        promos.forEach((node, index) => { node.style.display = displays[index]; });
                        return text;
                    }""",
                    list(CONFIRMED_PROMO_SELECTORS),
                )
            )
            if lesson.title and lesson.title.casefold() not in title.casefold():
                warnings.append(f"page title differs: {title!r}")
            warnings.extend(
                self._prepare_print_dom(page, lesson.title or title, lesson.canonical_url)
            )

            descriptor, chromium_name = tempfile.mkstemp(
                dir=destination.parent, prefix=f".{destination.stem}.", suffix=".chromium.pdf"
            )
            os.close(descriptor)
            chromium_pdf = Path(chromium_name)
            descriptor, final_name = tempfile.mkstemp(
                dir=destination.parent, prefix=f".{destination.stem}.", suffix=".final.pdf"
            )
            os.close(descriptor)
            final_pdf = Path(final_name)
            try:
                page.pdf(
                    path=chromium_pdf,
                    format="A4",
                    print_background=True,
                    prefer_css_page_size=True,
                    display_header_footer=False,
                    tagged=True,
                    outline=True,
                )
                add_metadata(chromium_pdf, final_pdf, lesson.title or title, lesson.canonical_url)
                # Tail completeness is checked by the validation command after the
                # source probe is persisted. PDF text extractors represent display
                # math differently, so it must not prevent atomic persistence here.
                check = validate_pdf(final_pdf, lesson.title)
                if not check.valid:
                    raise RuntimeError(f"generated PDF failed validation: {check.error}")
                os.replace(final_pdf, destination)
            finally:
                chromium_pdf.unlink(missing_ok=True)
                final_pdf.unlink(missing_ok=True)
            return ExportResult(
                path=destination,
                page_count=check.page_count,
                size=check.size,
                source_text_length=len(source_text),
                source_tail=source_text[-300:],
                warnings=warnings,
            )
        except BaseException:
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            try:
                page.screenshot(path=artifacts_dir / f"{lesson.slug}_{stamp}.png", full_page=True)
                (artifacts_dir / f"{lesson.slug}_{stamp}.html").write_text(
                    page.content(), encoding="utf-8"
                )
            except Exception:
                pass
            raise
        finally:
            page.close()


def backoff_seconds(attempt: int) -> float:
    """Bounded retry delay with small jitter."""
    return min(20.0, 1.5 * (2 ** max(0, attempt - 1))) + random.uniform(0, 0.4)
