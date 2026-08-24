"""Playwright-based lesson export with explicit readiness checks."""

import base64
import logging
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from .models import Lesson
from .pdf_utils import add_metadata, validate_pdf

LOGGER = logging.getLogger("handbook")

CONTENT_SELECTOR = "#wysiwyg-client-content"
CONFIRMED_PROMO_SELECTORS = ("#inline-hanbook-community-banner",)
LEGACY_IMAGE_FALLBACKS = {
    "/1_d6deb4a9a1.svg": 1,
    "/Dice_2_b_svg_6c29bed6c9.png": 2,
    "/Dice_3_b_svg_08ff3a5f26.png": 3,
    "/Dice_4_b_svg_e5bfd0baa3.png": 4,
    "/Dice_5_b_svg_55095e524d.png": 5,
    "/2_a00a98e5e6.svg": 6,
}
IMAGE_SOURCE_FALLBACKS = {
    "/page1_1500px_Dirichlet_pdf_961f276adf.jpg": {
        "url": (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/7/74/Dirichlet.pdf/"
            "page1-1280px-Dirichlet.pdf.jpg"
        ),
        "alt": "Плотности распределения Дирихле при четырёх наборах параметров",
        "credit": "Nerebur, CC BY-SA 4.0, Wikimedia Commons",
        "credit_url": "https://commons.wikimedia.org/wiki/File:Dirichlet.pdf",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
    }
}
IFRAME_SEMANTIC_FALLBACKS = {
    "/slider_gaussian_2d_044a5877b0.html": {
        "kind": "gaussian-2d-contours",
        "title": "Контуры двумерного нормального распределения",
    },
    "/binomials_CLT_b73d4eacfb.html": {
        "kind": "binomial-clt",
        "title": "ЦПТ для средних из Bin(30, 0.3)",
    },
    "/uniform_stats_cf66cbd1c0.html": {
        "kind": "uniform-statistics",
        "title": "Среднее и медиана выборок из U[0, 10]",
    },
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
.handbook-media-credit { display: block; margin-top: 4px; font-size: 9px; color: #555; }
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
    media_audit: dict[str, Any]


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
        self._source_fallbacks: dict[str, dict[str, Any]] = {}

    def __enter__(self) -> "LessonExporter":
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=not self.headed)
        self._context = self._browser.new_context(
            viewport={"width": 1440, "height": 1100},
            device_scale_factor=1,
            locale="ru-RU",
        )
        self._context.set_default_timeout(self.timeout_ms)
        self._source_fallbacks = self._prefetch_source_fallbacks()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()

    def _prefetch_source_fallbacks(self) -> dict[str, dict[str, Any]]:
        """Fetch credited recovery images outside the page CSP and verify their bytes."""
        if not self._context:
            return {}
        resolved: dict[str, dict[str, Any]] = {}
        for suffix, metadata in IMAGE_SOURCE_FALLBACKS.items():
            try:
                response = self._context.request.get(metadata["url"], timeout=self.timeout_ms)
                body = response.body()
                content_type = response.headers.get("content-type", "").split(";", 1)[0]
                if not response.ok or not content_type.startswith("image/") or len(body) < 200:
                    LOGGER.warning(
                        "credited image fallback rejected: url=%s status=%s type=%s bytes=%d",
                        metadata["url"],
                        response.status,
                        content_type,
                        len(body),
                    )
                    continue
                resolved[suffix] = {
                    **metadata,
                    "url": f"data:{content_type};base64,{base64.b64encode(body).decode('ascii')}",
                    "display_url": metadata["url"],
                    "bytes": len(body),
                }
            except Exception:
                continue
        return resolved

    def _recover_original_yandex_images(
        self, page: Page, broken: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Embed original Yandex image bytes when Chromium failed to finish loading them."""
        if not self._context:
            return []
        recovered: list[dict[str, Any]] = []
        urls = {
            item.get("src", "") for item in broken if item.get("kind") == "img" and item.get("src")
        }
        for url in sorted(urls):
            host = (urlsplit(url).hostname or "").casefold()
            if not (
                host == "yastatic.net"
                or host.endswith(".yastatic.net")
                or host == "yandex.ru"
                or host.endswith(".yandex.ru")
            ):
                continue
            try:
                response = self._context.request.get(url, timeout=self.timeout_ms)
                body = response.body()
                content_type = response.headers.get("content-type", "").split(";", 1)[0]
                if not response.ok or not content_type.startswith("image/") or len(body) < 200:
                    LOGGER.warning(
                        "source image recovery rejected: url=%s status=%s type=%s bytes=%d",
                        url,
                        response.status,
                        content_type,
                        len(body),
                    )
                    continue
                data_url = f"data:{content_type};base64,{base64.b64encode(body).decode('ascii')}"
                states = page.locator(CONTENT_SELECTOR).evaluate(
                    """async (element, payload) => {
                        const matches = [...element.querySelectorAll('img')].filter(image => {
                            const src = image.currentSrc || image.src
                                || image.getAttribute('src') || '';
                            return src === payload.originalUrl;
                        });
                        const waitForImage = image => new Promise(resolve => {
                            let settled = false;
                            const finish = () => {
                                if (!settled) {
                                    settled = true;
                                    resolve();
                                }
                            };
                            if (image.complete) {
                                finish();
                                return;
                            }
                            image.addEventListener('load', finish, {once: true});
                            image.addEventListener('error', finish, {once: true});
                            setTimeout(finish, 12000);
                        });
                        const waits = matches.map(waitForImage);
                        for (const image of matches) {
                            image.removeAttribute('loading');
                            image.loading = 'eager';
                            image.decoding = 'sync';
                            image.srcset = '';
                            image.src = payload.dataUrl;
                            image.setAttribute('data-handbook-fallback', 'original-source-fetch');
                        }
                        await Promise.all(waits);
                        return matches.map(image => ({
                            loaded: image.complete && image.naturalWidth > 0,
                            naturalWidth: image.naturalWidth,
                            naturalHeight: image.naturalHeight,
                            renderedWidth: image.getBoundingClientRect().width,
                            renderedHeight: image.getBoundingClientRect().height,
                        }));
                    }""",
                    {"originalUrl": url, "dataUrl": data_url},
                )
                if states and all(item["loaded"] for item in states):
                    recovered.append(
                        {
                            "kind": "original-source-fetch",
                            "originalUrl": url,
                            "bytes": len(body),
                            "instances": len(states),
                            "dimensions": [
                                [item["naturalWidth"], item["naturalHeight"]] for item in states
                            ],
                            "renderedDimensions": [
                                [item["renderedWidth"], item["renderedHeight"]] for item in states
                            ],
                        }
                    )
                else:
                    LOGGER.warning(
                        "source image recovery failed in DOM: url=%s matches=%d states=%s",
                        url,
                        len(states),
                        states,
                    )
            except Exception as error:
                LOGGER.warning("source image recovery error for %s: %s", url, error)
                continue
        return recovered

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
        media_audit = page.locator(CONTENT_SELECTOR).evaluate(
            """async (element, options) => {
                const excluded = node => options.promoSelectors.some(
                    selector => node.closest(selector)
                );
                const waitForImage = (image, timeout = 12000) => new Promise(resolve => {
                    let settled = false;
                    const finish = () => {
                        if (!settled) {
                            settled = true;
                            resolve();
                        }
                    };
                    if (image.complete) {
                        finish();
                        return;
                    }
                    image.addEventListener('load', finish, {once: true});
                    image.addEventListener('error', finish, {once: true});
                    setTimeout(finish, timeout);
                });
                const probeUrl = url => new Promise(resolve => {
                    const probe = new Image();
                    let settled = false;
                    const finish = loaded => {
                        if (!settled) {
                            settled = true;
                            resolve({
                                url,
                                loaded,
                                naturalWidth: probe.naturalWidth,
                                naturalHeight: probe.naturalHeight,
                            });
                        }
                    };
                    probe.addEventListener('load', () => finish(true), {once: true});
                    probe.addEventListener('error', () => finish(false), {once: true});
                    probe.src = url;
                    if (probe.complete) finish(probe.naturalWidth > 0);
                    setTimeout(() => finish(false), 12000);
                });
                const createDice = (face, original) => {
                    const ns = 'http://www.w3.org/2000/svg';
                    const svg = document.createElementNS(ns, 'svg');
                    svg.setAttribute('viewBox', '0 0 100 100');
                    svg.setAttribute('width', original.getAttribute('width') || '40');
                    svg.setAttribute('height', original.getAttribute('height') || '40');
                    svg.setAttribute('role', 'img');
                    svg.setAttribute('aria-label', `Грань кубика: ${face}`);
                    svg.setAttribute('data-handbook-fallback', 'legacy-dice');
                    svg.style.cssText = original.style.cssText;
                    const rect = document.createElementNS(ns, 'rect');
                    rect.setAttribute('x', '5');
                    rect.setAttribute('y', '5');
                    rect.setAttribute('width', '90');
                    rect.setAttribute('height', '90');
                    rect.setAttribute('rx', '15');
                    rect.setAttribute('fill', 'white');
                    rect.setAttribute('stroke', '#111');
                    rect.setAttribute('stroke-width', '6');
                    svg.append(rect);
                    const positions = {
                        1: [[50, 50]],
                        2: [[28, 28], [72, 72]],
                        3: [[28, 28], [50, 50], [72, 72]],
                        4: [[28, 28], [72, 28], [28, 72], [72, 72]],
                        5: [[28, 28], [72, 28], [50, 50], [28, 72], [72, 72]],
                        6: [[28, 25], [28, 50], [28, 75], [72, 25], [72, 50], [72, 75]],
                    };
                    for (const [cx, cy] of positions[face]) {
                        const pip = document.createElementNS(ns, 'circle');
                        pip.setAttribute('cx', String(cx));
                        pip.setAttribute('cy', String(cy));
                        pip.setAttribute('r', '8');
                        pip.setAttribute('fill', '#111');
                        svg.append(pip);
                    }
                    return svg;
                };

                const images = [...element.querySelectorAll('img')].filter(img => !excluded(img));
                await Promise.all(images.map(image => waitForImage(image)));
                const imageStates = [];
                const fallbacks = [];
                const recovered = [];
                for (const image of images) {
                    let src = image.currentSrc || image.src || image.getAttribute('src') || '';
                    const fallback = Object.entries(options.fallbacks)
                        .find(([suffix]) => src.includes(suffix));
                    if (image.complete && !image.naturalWidth && fallback) {
                        image.replaceWith(createDice(Number(fallback[1]), image));
                        fallbacks.push({kind: 'legacy-dice', src, face: Number(fallback[1])});
                        continue;
                    }
                    const sourceFallback = Object.entries(options.sourceFallbacks)
                        .find(([suffix]) => src.includes(suffix));
                    if (image.complete && !image.naturalWidth && sourceFallback) {
                        const originalUrl = src;
                        const replacement = sourceFallback[1];
                        image.srcset = '';
                        image.src = replacement.url;
                        image.alt = replacement.alt;
                        image.setAttribute('data-handbook-fallback', 'source-mirror');
                        await waitForImage(image);
                        src = image.currentSrc || image.src;
                        if (image.complete && image.naturalWidth > 0) {
                            const credit = document.createElement('small');
                            credit.className = 'handbook-media-credit';
                            const sourceLink = document.createElement('a');
                            sourceLink.href = replacement.credit_url;
                            sourceLink.textContent = replacement.credit;
                            const licenseLink = document.createElement('a');
                            licenseLink.href = replacement.license_url;
                            licenseLink.textContent = 'лицензия';
                            credit.append(
                                'Источник fallback: ', sourceLink, ' (', licenseLink, ')'
                            );
                            const figure = image.closest('figure');
                            (figure || image.parentElement).append(credit);
                            recovered.push({
                                kind: 'source-mirror',
                                originalUrl,
                                replacementUrl: replacement.display_url || src,
                                bytes: replacement.bytes || null,
                                credit: replacement.credit,
                            });
                        }
                    }
                    imageStates.push({
                        kind: 'img',
                        src,
                        alt: image.getAttribute('alt') || '',
                        complete: image.complete,
                        loaded: image.complete && image.naturalWidth > 0,
                        naturalWidth: image.naturalWidth,
                        naturalHeight: image.naturalHeight,
                        renderedWidth: image.getBoundingClientRect().width,
                        renderedHeight: image.getBoundingClientRect().height,
                    });
                }

                const styleUrls = new Map();
                const urlPattern = /url\\((?:"([^"]*)"|'([^']*)'|([^)]*))\\)/g;
                for (const node of [element, ...element.querySelectorAll('*')]) {
                    if (excluded(node)) continue;
                    const style = getComputedStyle(node);
                    for (const property of [
                        'backgroundImage', 'maskImage', 'borderImageSource', 'listStyleImage'
                    ]) {
                        const value = style[property];
                        if (!value || value === 'none') continue;
                        for (const match of value.matchAll(urlPattern)) {
                            const raw = (match[1] || match[2] || match[3] || '').trim();
                            if (!raw) continue;
                            const url = new URL(raw, document.baseURI).href;
                            styleUrls.set(`${property}:${url}`, {kind: property, url});
                        }
                    }
                }
                const styledImages = await Promise.all(
                    [...styleUrls.values()].map(async item => ({
                        ...item,
                        ...await probeUrl(item.url),
                    }))
                );

                const posters = [...element.querySelectorAll('video[poster]')]
                    .filter(video => !excluded(video))
                    .map(video => new URL(video.getAttribute('poster'), document.baseURI).href);
                const posterStates = await Promise.all(posters.map(async url => ({
                    kind: 'video-poster',
                    ...await probeUrl(url),
                })));

                const svgStates = [...element.querySelectorAll('svg')]
                    .filter(svg => !excluded(svg))
                    .map(svg => ({
                        kind: 'svg',
                        label: svg.getAttribute('aria-label') || svg.getAttribute('title') || '',
                        childCount: svg.childElementCount,
                        markupLength: svg.outerHTML.length,
                        renderedWidth: svg.getBoundingClientRect().width,
                        renderedHeight: svg.getBoundingClientRect().height,
                        loaded: svg.childElementCount > 0 && svg.outerHTML.length > 40,
                    }));

                const broken = [
                    ...imageStates.filter(item => !item.loaded),
                    ...styledImages.filter(item => !item.loaded),
                    ...posterStates.filter(item => !item.loaded),
                    ...svgStates.filter(item => !item.loaded),
                ];
                return {
                    images: imageStates,
                    styledImages,
                    videoPosters: posterStates,
                    svgs: svgStates,
                    fallbacks,
                    recovered,
                    broken,
                };
            }""",
            {
                "promoSelectors": list(CONFIRMED_PROMO_SELECTORS),
                "fallbacks": LEGACY_IMAGE_FALLBACKS,
                "sourceFallbacks": self._source_fallbacks,
            },
        )
        direct_recovered = self._recover_original_yandex_images(page, media_audit["broken"])
        if direct_recovered:
            recovered_urls = {item["originalUrl"] for item in direct_recovered}
            recovered_states = {
                item["originalUrl"]: {
                    "natural": item["dimensions"][0],
                    "rendered": item["renderedDimensions"][0],
                }
                for item in direct_recovered
            }
            media_audit["broken"] = [
                item for item in media_audit["broken"] if item.get("src") not in recovered_urls
            ]
            for image in media_audit["images"]:
                if image.get("src") in recovered_urls:
                    state = recovered_states[image["src"]]
                    image["complete"] = True
                    image["loaded"] = True
                    image["recovered"] = "original-source-fetch"
                    image["naturalWidth"], image["naturalHeight"] = state["natural"]
                    image["renderedWidth"], image["renderedHeight"] = state["rendered"]
            media_audit["recovered"].extend(direct_recovered)
        broken = media_audit["broken"]
        if broken:
            raise RuntimeError(f"{len(broken)} visual assets failed to load: {broken[:3]}")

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
        if media_audit["fallbacks"]:
            warnings.append(
                "reconstructed "
                f"{len(media_audit['fallbacks'])} unavailable legacy dice images as inline SVG"
            )
        if media_audit["recovered"]:
            warnings.append(
                f"recovered {len(media_audit['recovered'])} unavailable images "
                "from verified source bytes or credited mirrors"
            )
        if details_opened:
            warnings.append(f"expanded {details_opened} educational details blocks")
        if special["iframe"]:
            warnings.append(f"lesson contains {special['iframe']} iframe elements")
        snapshot["special"] = special
        snapshot["media_audit"] = media_audit
        return snapshot, warnings

    def _snapshot_iframes(self, page: Page) -> list[dict[str, Any]]:
        """Replace visible iframes with verified PNG snapshots before printing."""
        states: list[dict[str, Any]] = []
        count = page.locator(f"{CONTENT_SELECTOR} iframe").count()
        for index in range(count):
            iframe = page.locator(f"{CONTENT_SELECTOR} iframe").first
            info = iframe.evaluate(
                """node => ({
                    src: node.src || node.getAttribute('src') || '',
                    title: node.getAttribute('title') || node.getAttribute('aria-label') || '',
                    width: node.getBoundingClientRect().width,
                    height: node.getBoundingClientRect().height,
                    visible: getComputedStyle(node).display !== 'none'
                        && getComputedStyle(node).visibility !== 'hidden'
                        && node.getBoundingClientRect().width > 1
                        && node.getBoundingClientRect().height > 1,
                })"""
            )
            frame_text = ""
            try:
                handle = iframe.element_handle()
                frame = handle.content_frame() if handle else None
                if frame:
                    frame.wait_for_load_state(
                        "domcontentloaded", timeout=min(10_000, self.timeout_ms)
                    )
                    frame_text = frame.locator("body").inner_text(
                        timeout=min(5_000, self.timeout_ms)
                    )
            except Exception:
                frame_text = ""
            normalized_frame_text = _compact(frame_text).casefold()
            error_markers = (
                "403 forbidden",
                "404 not found",
                "500 internal server error",
                "502 bad gateway",
                "503 service unavailable",
            )
            frame_error = next(
                (marker for marker in error_markers if marker in normalized_frame_text), None
            )
            semantic_fallback = next(
                (
                    metadata
                    for suffix, metadata in IFRAME_SEMANTIC_FALLBACKS.items()
                    if suffix in info["src"]
                ),
                None,
            )
            if frame_error:
                if not semantic_fallback:
                    raise RuntimeError(
                        f"iframe returned an error page ({frame_error}): "
                        f"{info['src'] or '<no src>'}"
                    )
                iframe.evaluate(
                    """(node, payload) => {
                        const ns = 'http://www.w3.org/2000/svg';
                        const figure = document.createElement('figure');
                        figure.className = 'handbook-iframe-semantic-fallback';
                        const svg = document.createElementNS(ns, 'svg');
                        svg.setAttribute(
                            'viewBox',
                            ['binomial-clt', 'uniform-statistics'].includes(payload.kind)
                                ? '0 0 720 500'
                                : '0 0 720 320'
                        );
                        svg.setAttribute('role', 'img');
                        svg.setAttribute('aria-label', payload.title);
                        svg.setAttribute('data-handbook-fallback', payload.kind);
                        const add = (name, attributes, text = '') => {
                            const item = document.createElementNS(ns, name);
                            for (const [key, value] of Object.entries(attributes)) {
                                item.setAttribute(key, String(value));
                            }
                            item.textContent = text;
                            svg.append(item);
                            return item;
                        };
                        if (payload.kind === 'binomial-clt') {
                            add('rect', {x: 0, y: 0, width: 720, height: 500, fill: '#f7f9fc'});
                            add('text', {
                                x: 360, y: 27, 'text-anchor': 'middle',
                                'font-size': 18, 'font-family': 'Arial, sans-serif', fill: '#111'
                            }, payload.title);
                            const logFactorial = value => {
                                let result = 0;
                                for (let current = 2; current <= value; current += 1) {
                                    result += Math.log(current);
                                }
                                return result;
                            };
                            const binomialPmf = (successes, trials, probability) => Math.exp(
                                logFactorial(trials)
                                - logFactorial(successes)
                                - logFactorial(trials - successes)
                                + successes * Math.log(probability)
                                + (trials - successes) * Math.log(1 - probability)
                            );
                            const panels = [
                                {n: 1, x: 25, y: 45},
                                {n: 2, x: 365, y: 45},
                                {n: 5, x: 25, y: 255},
                                {n: 30, x: 365, y: 255},
                            ];
                            for (const panel of panels) {
                                const left = panel.x + 38;
                                const top = panel.y + 25;
                                const width = 280;
                                const height = 125;
                                const axisY = top + height;
                                const trials = 30 * panel.n;
                                const mean = trials * 0.3;
                                const standardDeviation = Math.sqrt(trials * 0.3 * 0.7);
                                const xAt = z => left + ((z + 3.5) / 7) * width;
                                const yAt = density => axisY - (density / 0.45) * height;
                                add('rect', {
                                    x: panel.x, y: panel.y, width: 330, height: 195,
                                    rx: 6, fill: '#fff', stroke: '#d6dce5'
                                });
                                add('text', {
                                    x: panel.x + 165, y: panel.y + 20, 'text-anchor': 'middle',
                                    'font-size': 15, 'font-family': 'Arial, sans-serif',
                                    fill: '#111'
                                }, `n = ${panel.n}`);
                                add('line', {
                                    x1: left, y1: axisY, x2: left + width, y2: axisY,
                                    stroke: '#6b7280', 'stroke-width': 1
                                });
                                add('line', {
                                    x1: xAt(0), y1: top, x2: xAt(0), y2: axisY,
                                    stroke: '#d1d5db', 'stroke-width': 1
                                });
                                const barWidth = Math.max(
                                    1.2, (width / 7) * (1 / standardDeviation) * 0.82
                                );
                                for (let successes = 0; successes <= trials; successes += 1) {
                                    const z = (successes - mean) / standardDeviation;
                                    if (z < -3.5 || z > 3.5) continue;
                                    const density = binomialPmf(successes, trials, 0.3)
                                        * standardDeviation;
                                    const barTop = yAt(density);
                                    add('rect', {
                                        x: xAt(z) - barWidth / 2,
                                        y: barTop,
                                        width: barWidth,
                                        height: Math.max(0, axisY - barTop),
                                        fill: '#7aa6d8', opacity: 0.8
                                    });
                                }
                                let path = '';
                                for (let step = 0; step <= 100; step += 1) {
                                    const z = -3.5 + step * 0.07;
                                    const density = Math.exp(-(z ** 2) / 2)
                                        / Math.sqrt(2 * Math.PI);
                                    path += `${step ? ' L' : 'M'} ${xAt(z)} ${yAt(density)}`;
                                }
                                add('path', {
                                    d: path, fill: 'none', stroke: '#c43d3d', 'stroke-width': 2.5
                                });
                                for (const tick of [-3, 0, 3]) {
                                    add('text', {
                                        x: xAt(tick), y: axisY + 16, 'text-anchor': 'middle',
                                        'font-size': 11, 'font-family': 'Arial, sans-serif',
                                        fill: '#4b5563'
                                    }, String(tick));
                                }
                                add('text', {
                                    x: left + width, y: axisY + 16, 'text-anchor': 'end',
                                    'font-size': 11, 'font-family': 'Arial, sans-serif',
                                    fill: '#4b5563'
                                }, 'z');
                            }
                            figure.append(svg);
                            const caption = document.createElement('figcaption');
                            caption.textContent = (
                                'Нормированное распределение среднего для Xᵢ ~ Bin(30, 0.3): '
                                + 'столбцы — точные биномиальные вероятности, '
                                + 'красная линия — N(0, 1).'
                            );
                            figure.append(caption);
                            node.replaceWith(figure);
                            return;
                        }
                        if (payload.kind === 'uniform-statistics') {
                            add('rect', {x: 0, y: 0, width: 720, height: 500, fill: '#f7f9fc'});
                            add('text', {
                                x: 360, y: 27, 'text-anchor': 'middle',
                                'font-size': 18, 'font-family': 'Arial, sans-serif', fill: '#111'
                            }, payload.title);
                            let randomState = 0x5eed1234;
                            const random = () => {
                                randomState = (1664525 * randomState + 1013904223) >>> 0;
                                return randomState / 4294967296;
                            };
                            const panels = [
                                {n: 10, x: 25, y: 45},
                                {n: 100, x: 365, y: 45},
                                {n: 1000, x: 25, y: 255},
                                {n: 10000, x: 365, y: 255},
                            ];
                            for (const panel of panels) {
                                const left = panel.x + 42;
                                const top = panel.y + 29;
                                const width = 270;
                                const height = 135;
                                const radius = 4 * 5 / Math.sqrt(panel.n + 3);
                                const xAt = value => left + ((value - (5 - radius))
                                    / (2 * radius)) * width;
                                const yAt = value => top + height - ((value - (5 - radius))
                                    / (2 * radius)) * height;
                                add('rect', {
                                    x: panel.x, y: panel.y, width: 330, height: 195,
                                    rx: 6, fill: '#fff', stroke: '#d6dce5'
                                });
                                add('text', {
                                    x: panel.x + 165, y: panel.y + 20, 'text-anchor': 'middle',
                                    'font-size': 15, 'font-family': 'Arial, sans-serif',
                                    fill: '#111'
                                }, `n = ${panel.n}`);
                                add('line', {
                                    x1: left, y1: top + height, x2: left + width, y2: top + height,
                                    stroke: '#6b7280', 'stroke-width': 1
                                });
                                add('line', {
                                    x1: left, y1: top, x2: left, y2: top + height,
                                    stroke: '#6b7280', 'stroke-width': 1
                                });
                                const lineStart = Math.max(5 - radius, 5 - radius / Math.sqrt(3));
                                const lineEnd = Math.min(5 + radius, 5 + radius / Math.sqrt(3));
                                add('line', {
                                    x1: xAt(lineStart),
                                    y1: yAt(5 + Math.sqrt(3) * (lineStart - 5)),
                                    x2: xAt(lineEnd),
                                    y2: yAt(5 + Math.sqrt(3) * (lineEnd - 5)),
                                    stroke: '#c43d3d', 'stroke-width': 2
                                });
                                for (let replicate = 0; replicate < 200; replicate += 1) {
                                    const values = [];
                                    let sum = 0;
                                    for (let sample = 0; sample < panel.n; sample += 1) {
                                        const value = random() * 10;
                                        values.push(value);
                                        sum += value;
                                    }
                                    values.sort((first, second) => first - second);
                                    const middle = panel.n / 2;
                                    const mean = sum / panel.n;
                                    const median = (values[middle - 1] + values[middle]) / 2;
                                    add('circle', {
                                        cx: xAt(mean), cy: yAt(median), r: 1.35,
                                        fill: '#3568a8', opacity: 0.45
                                    });
                                }
                                add('text', {
                                    x: left + width, y: top + height + 17, 'text-anchor': 'end',
                                    'font-size': 10, 'font-family': 'Arial, sans-serif',
                                    fill: '#4b5563'
                                }, 'среднее');
                                add('text', {
                                    x: left + 4, y: top + 11, 'text-anchor': 'start',
                                    'font-size': 10, 'font-family': 'Arial, sans-serif',
                                    fill: '#4b5563'
                                }, 'медиана');
                            }
                            figure.append(svg);
                            const caption = document.createElement('figcaption');
                            caption.textContent = (
                                'По 200 воспроизводимых i.i.d. выборок; красная линия: '
                                + 'y = 5 + √3(x − 5). С ростом n обе оценки '
                                + 'концентрируются около 5.'
                            );
                            figure.append(caption);
                            node.replaceWith(figure);
                            return;
                        }
                        add('rect', {x: 0, y: 0, width: 720, height: 320, fill: '#f7f9fc'});
                        add('text', {
                            x: 360, y: 28, 'text-anchor': 'middle',
                            'font-size': 18, 'font-family': 'Arial, sans-serif', fill: '#111'
                        }, payload.title);
                        const cases = [
                            {cx: 120, label: 'κ = 1', rx: 65, ry: 65},
                            {cx: 360, label: 'κ = 2', rx: 92, ry: 46},
                            {cx: 600, label: 'κ = 1/2', rx: 46, ry: 92},
                        ];
                        for (const item of cases) {
                            add('line', {
                                x1: item.cx - 105, y1: 245, x2: item.cx + 105, y2: 245,
                                stroke: '#6b7280', 'stroke-width': 1
                            });
                            add('line', {
                                x1: item.cx, y1: 55, x2: item.cx, y2: 275,
                                stroke: '#6b7280', 'stroke-width': 1
                            });
                            for (const scale of [1, 0.75, 0.5, 0.25]) {
                                add('ellipse', {
                                    cx: item.cx, cy: 165,
                                    rx: item.rx * scale, ry: item.ry * scale,
                                    fill: scale === 0.25 ? '#3568a8' : 'none',
                                    stroke: '#3568a8', 'stroke-width': 2,
                                    opacity: 1 - scale * 0.25
                                });
                            }
                            add('text', {
                                x: item.cx, y: 300, 'text-anchor': 'middle',
                                'font-size': 16, 'font-family': 'Arial, sans-serif', fill: '#111'
                            }, item.label);
                        }
                        figure.append(svg);
                        const caption = document.createElement('figcaption');
                        caption.textContent = 'κ = σ₁/σ₂ задаёт отношение длин главных осей.';
                        figure.append(caption);
                        node.replaceWith(figure);
                    }""",
                    semantic_fallback,
                )
                states.append(
                    {
                        **info,
                        "index": index,
                        "status": "semantic-fallback",
                        "fallback_kind": semantic_fallback["kind"],
                        "source_error": frame_error,
                    }
                )
                continue
            if not info["visible"]:
                iframe.evaluate("node => node.remove()")
                states.append({**info, "index": index, "status": "not-visible"})
                continue
            screenshot = iframe.screenshot(
                type="png", animations="disabled", timeout=self.timeout_ms
            )
            if len(screenshot) < 200:
                raise RuntimeError(
                    f"iframe snapshot is unexpectedly empty: {info['src'] or '<no src>'}"
                )
            data_url = "data:image/png;base64," + base64.b64encode(screenshot).decode("ascii")
            iframe.evaluate(
                """(node, payload) => {
                    const figure = document.createElement('figure');
                    figure.className = 'handbook-iframe-snapshot';
                    const image = document.createElement('img');
                    image.src = payload.dataUrl;
                    image.alt = payload.title || 'Снимок интерактивного материала';
                    figure.append(image);
                    if (payload.src) {
                        const caption = document.createElement('figcaption');
                        const link = document.createElement('a');
                        link.href = payload.src;
                        link.textContent = payload.title || 'Открыть интерактивный материал';
                        caption.append(link);
                        figure.append(caption);
                    }
                    node.replaceWith(figure);
                }""",
                {"dataUrl": data_url, "src": info["src"], "title": info["title"]},
            )
            states.append(
                {
                    **info,
                    "index": index,
                    "status": "snapshotted",
                    "png_bytes": len(screenshot),
                }
            )
        return states

    def _prepare_print_dom(
        self, page: Page, title: str, source_url: str
    ) -> tuple[list[str], dict[str, Any]]:
        iframe_states = self._snapshot_iframes(page)
        canvas_result = page.locator(CONTENT_SELECTOR).evaluate(
            """element => {
                const snapshots = [];
                const failures = [];
                for (const canvas of [...element.querySelectorAll('canvas')]) {
                    try {
                        if (canvas.width < 1 || canvas.height < 1) {
                            throw new Error(`invalid canvas size ${canvas.width}x${canvas.height}`);
                        }
                        const dataUrl = canvas.toDataURL('image/png');
                        if (dataUrl.length < 200) throw new Error('empty canvas snapshot');
                        const image = document.createElement('img');
                        image.src = dataUrl;
                        image.width = canvas.width;
                        image.height = canvas.height;
                        image.alt = canvas.getAttribute('aria-label')
                            || 'Interactive illustration snapshot';
                        canvas.replaceWith(image);
                        snapshots.push({
                            width: canvas.width,
                            height: canvas.height,
                            dataUrlLength: dataUrl.length,
                        });
                    } catch (error) {
                        failures.push(String(error));
                    }
                }
                return {snapshots, failures};
            }"""
        )
        if canvas_result["failures"]:
            raise RuntimeError(f"could not snapshot canvas elements: {canvas_result['failures']}")
        warnings: list[str] = []
        visible_iframes = [item for item in iframe_states if item["status"] == "snapshotted"]
        if visible_iframes:
            warnings.append(f"snapshotted {len(visible_iframes)} iframe elements for print")
        semantic_iframes = [item for item in iframe_states if item["status"] == "semantic-fallback"]
        if semantic_iframes:
            warnings.append(
                f"reconstructed {len(semantic_iframes)} unavailable iframe visualizations "
                "as semantic inline SVG"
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
        final_media = page.locator("#handbook-print-root").evaluate(
            """async root => {
                const images = [...root.querySelectorAll('img')];
                await Promise.all(images.map(image => {
                    if (image.complete) return Promise.resolve();
                    return new Promise(resolve => {
                        image.addEventListener('load', resolve, {once: true});
                        image.addEventListener('error', resolve, {once: true});
                        setTimeout(resolve, 12000);
                    });
                }));
                const imageStates = images.map(image => ({
                    src: image.currentSrc || image.src || image.getAttribute('src') || '',
                    alt: image.getAttribute('alt') || '',
                    loaded: image.complete && image.naturalWidth > 0,
                    naturalWidth: image.naturalWidth,
                    naturalHeight: image.naturalHeight,
                }));
                const svgs = [...root.querySelectorAll('svg')].map(svg => ({
                    label: svg.getAttribute('aria-label') || '',
                    childCount: svg.childElementCount,
                    markupLength: svg.outerHTML.length,
                    loaded: svg.childElementCount > 0 && svg.outerHTML.length > 40,
                }));
                return {
                    images: imageStates,
                    svgs,
                    broken: [
                        ...imageStates.filter(item => !item.loaded),
                        ...svgs.filter(item => !item.loaded),
                    ],
                    remainingCanvas: root.querySelectorAll('canvas').length,
                    remainingIframe: root.querySelectorAll('iframe').length,
                };
            }"""
        )
        if final_media["broken"]:
            raise RuntimeError(
                f"{len(final_media['broken'])} print visual assets failed: "
                f"{final_media['broken'][:3]}"
            )
        if final_media["remainingCanvas"] or final_media["remainingIframe"]:
            raise RuntimeError(
                "unresolved interactive media remain before print: "
                f"canvas={final_media['remainingCanvas']}, "
                f"iframe={final_media['remainingIframe']}"
            )
        return warnings, {
            "iframes": iframe_states,
            "canvases": canvas_result["snapshots"],
            "print": final_media,
        }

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
            print_warnings, print_media = self._prepare_print_dom(
                page, lesson.title or title, lesson.canonical_url
            )
            warnings.extend(print_warnings)
            media_audit = snapshot["media_audit"]
            media_audit.update(print_media)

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
                media_audit=media_audit,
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
