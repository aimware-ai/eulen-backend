"""DeepSeek's OCR API as an OCR engine behind §10.3.4's protocol (§7.6, §10.4).

**A candidate the bake-off scores, reached over the chat route's own account.** The OCR API
reads a page image and returns its text, $0.225 per 1,000 pages recognised and nothing for a
failed one (api-docs.deepseek.com/guides/ocr.md), against Azure Document Intelligence's $10.
It answers at the chat route's origin over `INFERENCE_API_KEY`, so scoring it adds no account
and no key. Whether it serves students is §10.3.4's acceptance gate's question, settled by
`tools/ocr_bakeoff.py` against the same 120 cases Azure was scored on.

**Each page is sent alone, as the PNG §10.3.2's renderer produced.** A document is never sent
whole: the renderer already decided which pages need pixels, and the page objects it keeps for
citation highlighting are the ones these rectangles are drawn on.

**What a page's text carries.** A recognised page is the model's raw output: each region as a
`ref` marker, a `box` marker holding `[[x1, y1, x2, y2]]` — its corners normalised to 0–1000 of
the page — and then the region's text, the markers spelled with fullwidth vertical bars
(U+FF5C). Each region becomes one block with its rectangle; where a region has no text after its
box, the text inside its `ref` is the block, so a layout that puts the reading inside the
reference is read the same way. Text outside any region is kept as a block with no rectangle
rather than dropped.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any, Final

import httpx2

from eulen.knowledge.geometry import Rect
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.render import rect_from_polygon

logger = logging.getLogger(__name__)

DEEPSEEK_OCR_ENGINE: Final = "deepseek-ocr"
OCR_PATH: Final = "/v1/tools/ocr"
PURPOSE: Final = "text_recognition"
"""Every image is recognised page by page under this purpose, with its regions' rectangles."""

PRICE_PER_PAGE_USD: Final = Decimal("0.000225")
"""$0.225 per 1,000 pages recognised (api-docs.deepseek.com/guides/ocr.md, Billing)."""

DEFAULT_CONCURRENCY: Final = 4
"""Pages in flight at once. The account allows 15 recognitions at a time, counted apart from
chat, and other work shares it."""

REQUEST_TIMEOUT_SECONDS: Final = 180.0
"""The service's own bound: 180 seconds from the start of the upload to the result."""

PAGE_ATTEMPTS: Final = 3
RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({429, 500, 503})
"""Busy, over the account's limit, or an internal error: the documented transient failures. A
`408` or `504` is a page too slow to recognise, which retrying does not change."""

BACKOFF_SECONDS: Final = 2.0
COORDINATE_SCALE: Final = 1000.0

_BAR: Final = chr(0xFF5C)
"""The fullwidth vertical bar (U+FF5C) the service's region markers are spelled with."""
_REGION: Final = re.compile(
    rf"<{_BAR}ref{_BAR}>((?:(?!<{_BAR}ref{_BAR}>).)*?)<{_BAR}/ref{_BAR}>\s*"
    rf"<{_BAR}box{_BAR}>\s*(\[[^<]*\]\])\s*<{_BAR}/box{_BAR}>",
    re.DOTALL,
)
"""A region: its label, then its box. One that never got its box ends where the next begins."""
_CORNERS: Final = re.compile(
    r"\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,"
    r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]"
)
_SPECIAL: Final = re.compile("<" + _BAR + "[^" + _BAR + "]*" + _BAR + ">")

HEADING_LABELS: Final[frozenset[str]] = frozenset({"title", "sub_title", "subtitle", "heading"})
TABLE_LABELS: Final[frozenset[str]] = frozenset({"table"})
CAPTION_LABELS: Final[frozenset[str]] = frozenset({"caption", "image_caption", "table_caption"})


class DeepSeekOcrEngine:
    """§10.3.4's OCR protocol over DeepSeek's OCR API."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str | None,
        handwriting_accepted: bool = False,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self._endpoint = endpoint
        self._api_key = api_key
        self._handwriting_accepted = handwriting_accepted
        self._concurrency = max(1, concurrency)
        self._billed = threading.Lock()
        self.cost_usd = 0.0
        """What this engine has been billed, from the pages the service reported recognising —
        read by the bake-off's report (`bakeoff.score_engine`)."""

    @property
    def name(self) -> str:
        return DEEPSEEK_OCR_ENGINE

    def available(self) -> bool:
        return bool(self._api_key and self._endpoint)

    def handles_handwriting(self) -> bool:
        """Whether §10.3.4's acceptance gate has cleared this engine for handwriting."""
        return self._handwriting_accepted

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        """Read rendered pages into §10.4's schema, `concurrency` pages at a time.

        `language` is not sent: the service takes no language and detects the script itself.
        A page that fails ends the document as a `DocumentParseError` carrying the pages already
        billed, because a document with a hole in it is not one a citation can trust.
        """
        del language
        if not images:
            return ParsedDocument(engine=DEEPSEEK_OCR_ENGINE, born_digital=False, page_count=0)
        with (
            httpx2.Client(timeout=REQUEST_TIMEOUT_SECONDS) as client,
            ThreadPoolExecutor(max_workers=min(self._concurrency, len(images))) as pool,
        ):
            futures = [pool.submit(self._page, client, image) for image in images]
            pages: list[ParsedPage] = []
            failure: DocumentParseError | None = None
            for future in futures:
                try:
                    pages.append(future.result())
                except DocumentParseError as error:
                    failure = failure or error
        if failure is not None:
            raise DocumentParseError(
                DEEPSEEK_OCR_ENGINE, failure.reason, billed_units=len(pages)
            ) from failure
        return ParsedDocument(
            pages=tuple(pages),
            engine=DEEPSEEK_OCR_ENGINE,
            born_digital=False,
            page_count=len(images),
        )

    def _page(self, client: httpx2.Client, image: PageImage) -> ParsedPage:
        payload = self._recognised(client, image)
        recognised = payload.get("pages")
        if not isinstance(recognised, list) or not recognised:
            raise DocumentParseError(DEEPSEEK_OCR_ENGINE, "no page in the result")
        with self._billed:
            self.cost_usd += float(PRICE_PER_PAGE_USD) * len(recognised)
        text = "\n".join(
            str(page.get("text") or "") for page in recognised if isinstance(page, dict)
        )
        truncated = any(
            isinstance(page, dict) and page.get("finish_reason") == "length" for page in recognised
        )
        if truncated:
            logger.warning(
                "An OCR page reached the service's output limit; its text is incomplete",
                extra={"ingestion_ocr_engine": DEEPSEEK_OCR_ENGINE, "ingestion_page": image.number},
            )
        return ParsedPage(number=image.number, blocks=blocks_of(text, image))

    def _recognised(self, client: httpx2.Client, image: PageImage) -> dict[str, Any]:
        """One page's recognition, retried on the documented transient failures."""
        for attempt in range(1, PAGE_ATTEMPTS + 1):
            try:
                response = client.post(
                    self._endpoint,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    data={"purpose": PURPOSE},
                    files={"file": (f"page-{image.number}.png", image.content, "image/png")},
                )
            except httpx2.TimeoutException as error:
                raise DocumentParseError(DEEPSEEK_OCR_ENGINE, "timeout") from error
            except httpx2.HTTPError as error:
                if attempt == PAGE_ATTEMPTS:
                    raise DocumentParseError(DEEPSEEK_OCR_ENGINE, type(error).__name__) from error
                time.sleep(BACKOFF_SECONDS * attempt)
                continue
            if response.status_code in RETRYABLE_STATUSES and attempt < PAGE_ATTEMPTS:
                time.sleep(BACKOFF_SECONDS * attempt)
                continue
            if response.status_code >= 400:
                raise DocumentParseError(DEEPSEEK_OCR_ENGINE, f"HTTP {response.status_code}")
            try:
                payload = response.json()
            except ValueError as error:
                raise DocumentParseError(DEEPSEEK_OCR_ENGINE, "unreadable result") from error
            if not isinstance(payload, dict):
                raise DocumentParseError(DEEPSEEK_OCR_ENGINE, "unreadable result")
            error_body = payload.get("error")
            if isinstance(error_body, dict):
                # Recognition started and then failed: a `200` carrying an error object, which
                # is not billed. Retried only where the service calls the failure transient.
                message = str(error_body.get("message") or "")
                if "try again" in message.casefold() and attempt < PAGE_ATTEMPTS:
                    time.sleep(BACKOFF_SECONDS * attempt)
                    continue
                raise DocumentParseError(
                    DEEPSEEK_OCR_ENGINE, str(error_body.get("code") or "recognition failed")
                )
            return payload
        raise DocumentParseError(DEEPSEEK_OCR_ENGINE, "attempts exhausted")  # pragma: no cover


def _kind(label: str) -> BlockKind:
    folded = label.strip().casefold()
    if folded in HEADING_LABELS:
        return BlockKind.HEADING
    if folded in TABLE_LABELS:
        return BlockKind.TABLE
    if folded in CAPTION_LABELS:
        return BlockKind.CAPTION
    return BlockKind.TEXT


def _clean(text: str) -> str:
    return _SPECIAL.sub("", text).strip()


def blocks_of(text: str, image: PageImage) -> tuple[ParsedBlock, ...]:
    """A page's raw output as blocks, each region with its rectangle (§10.4)."""
    regions = list(_REGION.finditer(text))
    blocks: list[ParsedBlock] = []
    leading = _clean(text[: regions[0].start()] if regions else text)
    if leading:
        blocks.append(ParsedBlock(text=leading))
    for index, region in enumerate(regions):
        end = regions[index + 1].start() if index + 1 < len(regions) else len(text)
        reference = _clean(region.group(1))
        following = _clean(text[region.end() : end])
        body = following or reference
        if not body:
            continue
        rect = _rect(region.group(2), image)
        blocks.append(
            ParsedBlock(
                text=body,
                kind=_kind(reference) if following else BlockKind.TEXT,
                page=image.number if rect is not None else None,
                bbox=rect,
            )
        )
    return tuple(blocks)


def _rect(boxes: str, image: PageImage) -> Rect | None:
    """The union of a region's boxes, converted from 0–1000 to the page's pixels."""
    corners = [tuple(float(value) for value in found) for found in _CORNERS.findall(boxes)]
    if not corners:
        return None
    left = min(box[0] for box in corners) * image.width / COORDINATE_SCALE
    top = min(box[1] for box in corners) * image.height / COORDINATE_SCALE
    right = max(box[2] for box in corners) * image.width / COORDINATE_SCALE
    bottom = max(box[3] for box in corners) * image.height / COORDINATE_SCALE
    return rect_from_polygon(((left, top), (right, top), (right, bottom), (left, bottom)), image)


__all__ = ["DEEPSEEK_OCR_ENGINE", "DeepSeekOcrEngine", "blocks_of"]
