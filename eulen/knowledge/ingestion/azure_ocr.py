"""Azure AI Document Intelligence — the production OCR engine (§7.6, §10.3.4, §10.4, §22.1).

**This is what §10.3.4's acceptance gate selected, and the first engine ever to clear
§7.6's handwriting bar.** Fourteen engines were scored on `eval/ocr/acceptance-v1` — 86
cases, both languages, all three modalities, one protocol — and the record is in
`eval/ocr/README.md`. Against the engine this replaced, on Arabic:

| measure | `azure-document-intelligence` | `paddleocr` (superseded) |
|---|---|---|
| typeset — character fidelity | **0.931** | 0.722 |
| typeset — reading order | **0.752** | 0.381 |
| handwriting — character fidelity | **0.793** | 0.386 |
| table — cell recall | **0.779** | 0.491 |
| seconds per page | **8.7** | 27.4 |

That table is the original 86-case comparison. The set has since been extended to 120 cases and
this engine re-scored (`acceptance-v1/report.json`, fingerprint `145f3790a858`): Arabic typeset
0.929, and the handwriting bar — the worse of the two languages — 0.808, still above the 0.75
floor, with 0 of 120 failed. Quote that run; the figures in the paragraph below are the 86-case
ones.

**Handwriting is now a claimed capability, and the claim is one number.** §10.3.4 scores the
bar as the *worse* of the two languages because §22.1 makes them equal: 0.793 Arabic against
0.808 English clears the 0.75 floor at 0.793. Every other engine scored across five rounds
failed it, and the best bar any of the other thirteen reached was 0.680. The two landing within
0.015 of each other is also the evidence that this is capability rather than corpus
memorisation — a model that had seen the Arabic handwriting set would score it far *above* its
English, which is the signature two other candidates showed and this one does not.

**A second vendor, entered deliberately.** A local engine runs on hardware Eulen already pays
for; this one bills per page, and §18.9 Group C names book-library OCR the largest single item on
the platform-cost register. `prebuilt-layout` rather than the cheaper
`prebuilt-read` because layout is the model that returns what §10.4 actually needs —
paragraphs with polygons, reading order, tables and paragraph roles — and `prebuilt-read`
returns text with word boxes and no structure. It is also the model that was measured; the
numbers above do not transfer to a model nobody scored.

**Pages are read concurrently and each is retried on its own.** A scanned book is hundreds of
sequential 5–9 second calls otherwise, and one dropped connection used to fail, and re-bill, the
whole document. A bounded pool (`INGESTION_OCR_CONCURRENCY`, default 4, under the service's
default quota of 15 submissions a second) reads pages; each page makes up to `PAGE_ATTEMPTS`
tries, waiting as long as the service asks (`Retry-After`) or backing off exponentially, and only
for what waiting can fix — throttling, a 5xx, a transport error. A refusal waiting cannot fix
(a bad key, a malformed request) ends at once. The pool is fed a stream of pages and takes the
next only when a worker is free, so it is as wide as the setting says whatever the caller's
batch size and never waits on the slowest page of a group (`recognise_stream`). The first page
to fail for good stops any page not yet started, and the error carries `billed_units`: the pages
the service had already analysed, which it bills whether or not the document later fails.

**Geometry is the reason this engine is adoptable at all** (§10.4). The most accurate engine
of the earlier rounds returned text without detections, and `EULEN_UX_BLUEPRINT.md` §6.2's
"exactly where the claim came from" is not satisfiable from text. This one returns a polygon
per paragraph, and its boxes were verified rather than trusted: 98.8% are well-formed and
75.4% are *well-grounded* — the box was cropped out of the page and read back by an
independent engine, and the text agreed. That is the highest grounding score in the whole
programme.

**The credential resolves per request from a reference, never a literal** (§9.3, §21.1).
`AzureKeyCredential` is mutable, so the client is built once and its key is refreshed from the
settings surface before every analysis — a rotated key takes effect on the next page rather
than the next deploy. No error raised here names the key, and none carries the provider's own
message: §21.1 keeps third-party error text out of anything durable.

**Configuration is not availability** (§32.44). An endpoint without a key, a key without an
endpoint, or an image that did not install the `ingest` group all report unavailable — so
`GET /v1/capabilities/attachments` stops offering images and scans rather than a student
discovering the gap after an upload. That is also why no operational value here is a
deployment blocker: an unconfigured Eulen is an Eulen with no OCR route, which is a coherent
deployment and always has been.

**Data minimisation is enforced here, not promised.** Hosted OCR is approved on one condition:
only the minimum content and metadata technically necessary to execute each OCR operation may
leave the system. What this engine sends is the page's own pixels and nothing else —
`_request` builds the one body, there is no filename, no document title, no student identifier,
no locale hint and no page range on it, and the bytes carry no EXIF because `render.single_image`
rebuilds every uploaded image from its pixels (a phone capture's GPS and device model are
document metadata the OCR operation does not need). Azure's own HTTP logging is silenced at the
client boundary so request metadata does not enter Eulen's logs, and a failure carries a status
code rather than the provider's prose (§21.1). The bytes leave once per page and are never
retained by Eulen beyond `page/` (§4.3); the service's own retention is its 24-hour analyze
window, and sending content inline rather than a blob URL is what keeps Azure's copy to that
window rather than to a stored object.
"""

from __future__ import annotations

import io
import logging
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import quote

from eulen.inference.client import CredentialError, CredentialReference
from eulen.knowledge.ingestion.checkpoint import PageOutcome, RecognitionHooks
from eulen.knowledge.ingestion.parsers import (
    BlockKind,
    DocumentParseError,
    PageImage,
    ParsedBlock,
    ParsedDocument,
    ParsedPage,
)
from eulen.knowledge.ingestion.render import rect_from_polygon
from eulen.services.backoff import retry_after_delay

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.ai.documentintelligence.models import AnalyzeResult, DocumentPage, DocumentSpan
    from azure.core.credentials import AzureKeyCredential

logger = logging.getLogger(__name__)

AZURE_DOCUMENT_INTELLIGENCE_ENGINE: Final = "azure-document-intelligence"
"""The value of `INGESTION_OCR_ENGINE`, and what `corpus_documents.parse_engine` stores."""

ANALYSIS_MODEL: Final = "prebuilt-layout"
"""The Document Intelligence model this engine calls, and the one that was measured.

**`prebuilt-read` was benchmarked against it on all 86 cases and rejected**, which is the
answer to the obvious question: Read is $1.50 per 1,000 pages against Layout's $10, an 85%
saving on the largest line in §18.9 Group C. It costs the reason this engine was adopted.
Arabic barely moves — typeset 0.924 against 0.931, handwriting 0.792 against 0.793, tables
0.755 against 0.779 — but **English handwriting collapses from 0.808 to 0.551**, which drops
§7.6's handwriting bar from 0.793 to 0.551 and fails the 0.75 floor. The bar is the worse of
the two languages (§22.1), so the saving buys back exactly the capability the gate was run to
establish. Latency is identical (8.63 against 8.66 seconds per page), so there is no second
reason to prefer it.

Not configuration, and now for a measured reason rather than a cautious one. A cheaper model
is a re-run of the acceptance gate, not an environment variable.
"""

API_VERSION: Final = "2024-11-30"
"""Pinned rather than left to the SDK's default, because the default moves with the package
and the published measurement was taken against this one."""

RESULT_MAPPING_VERSION: Final = 1
"""The version of the code that turns the service's answer into a `ParsedPage`
(`AzureDocumentIntelligenceEngine._page`, the side-limit reduction in `_service_image`, the
roles read in `HEADING_ROLES`). It is half of `checkpoint_fingerprint`: a checkpointed page is
the *mapped* page, so a change to the mapping must make every earlier row a miss. Bump it in
the same change as any edit that alters what a given service response maps to; it is the
only thing standing between a stale reading and a book."""

RESULT_POLL_SECONDS: Final = 2.0
"""How often an analysis recovered by id is asked about. The service's own guidance is to poll
a given analysis no more than once every two seconds (Microsoft Learn, *Service quotas and
limits*)."""

ANALYSIS_TIMEOUT_SECONDS: Final = 180.0
"""How long one page may take before the analysis is abandoned — submission, any throttling
wait and polling together.

Generous against a measured mean of 8.7 seconds per page, because the ceiling exists to stop a
worker thread being held by a request the service will never answer — not to enforce a latency
budget the batch pipeline does not have. The spread is what makes it generous rather than the
mean: over the acceptance corpus the same call ranged from 4.6 to 31.6 seconds, and the tail is
the service's own, not the client's. A shorter poll interval was measured and changes nothing
(8.27s against 8.11s over eight pages), because the SDK's poller already honours `Retry-After`
between status checks — which is why there is no polling knob here.

**The whole analysis, not just the polling.** This used to bound `poller.result()` alone,
while the submission ran under azure-core's default retry policy: ten retries, each waiting out
whatever `Retry-After` the service sent, uncapped, inside a seven-day operation timeout. A
throttled tier answers with exactly such a header, so one scanned page could hold an ingestion
worker for as long as the service chose — measured, not supposed: a batch run sat at zero CPU
inside azure-core's `_sleep_for_retry` for tens of minutes on a free-tier account.
"""

MAXIMUM_SIDE_PIXELS: Final = 10_000
MINIMUM_SIDE_PIXELS: Final = 50
"""The image dimensions Document Intelligence accepts: "between 50 pixels x 50 pixels and 10,000
pixels x 10,000 pixels" (Microsoft Learn, *Document layout analysis*, input requirements for the
2024-11-30 API, read 2026-10-06) — **each side**, not their product.

Eulen's own bound on a rendered page is a pixel *count* (`render.MAXIMUM_RENDER_PIXELS`, 40
megapixels, an allocation guard), so a long phone screenshot of 1,080 x 20,000 (21.6 MP) or a
12,000 x 3,000 panorama passes it and was then refused by the service after the upload had been
accepted. `_service_image` closes that gap for the bytes sent only.
"""

DEFAULT_CONCURRENCY: Final = 4
"""How many pages of one document are analysed at once.

Document Intelligence's S0 default is **15 analyze submissions and 50 result reads per
second** per resource (Microsoft Learn, *Service quotas and limits*, read 2026-10-11), and its
guidance is to raise load gradually and poll a given analysis no more than once every two
seconds. Four concurrent pages is about two reads per second and well under both ceilings,
while turning a measured 5–9 seconds per page into a book in minutes rather than hours — the
difference between a scanned upload finishing inside its job's time limit and not. A deployment
with a raised quota raises `INGESTION_OCR_CONCURRENCY`; the engine never assumes one."""

PAGE_ATTEMPTS: Final = 3
"""How many times one page is attempted before the document fails.

Only for the failures a later attempt can fix — a throttle the deadline could not absorb, a 5xx,
a dropped connection. A refusal that is the same on every attempt (a bad key, an unreadable
image) fails the first time."""

RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 429, 500, 502, 503, 504})
"""Responses a later attempt can succeed where this one failed — azure-core's own set.

Every other refusal (a bad key, an unreadable image, a quota the account has exhausted) is the
same refusal on the next attempt, so waiting for it only delays an honest failure.
"""

SERVER_ERROR: Final = 500

PAGE_REFUSALS: Final[frozenset[str]] = frozenset(
    {"InvalidContent", "InvalidContentDimensions", "InvalidContentLength", "UnsupportedContent"}
)
"""The service's own codes for a page it cannot read: every one it documents
(learn.microsoft.com/azure/ai-services/document-intelligence/how-to-guides/resolve-errors), so a
refusal without one, whatever its status, is of the request."""

_FAILED_AFTER_ACCEPTANCE: Final = 200
"""The status of an analysis the service accepted and then reported as failed: that of the answer
which reported it."""

SERVICE_DOWN: Final = "The OCR service cannot be used"
"""What an operator is alerted by (`OPERATIONS.md`, "The OCR service cannot be used")."""


class OcrServiceError(DocumentParseError):
    """The service could not be reached, did not answer in time, was failing, or refused Eulen's
    account: a fault in the service or its configuration, never in the page it was given."""


def _refuses_page(error: Exception) -> bool:
    """Whether `error` is about the page it was given. Anything not known to be is the service's or
    its configuration's, so that a fault nobody foresaw alerts rather than passes for a bad file."""
    from azure.core.exceptions import HttpResponseError

    if not isinstance(error, HttpResponseError):
        return False
    codes: list[object] = []
    if error.error is not None:
        codes.append(error.error.code)
        inner: object = error.error.innererror
        while isinstance(inner, Mapping):
            codes.append(inner.get("code"))
            inner = inner.get("innererror")
    return any(code in PAGE_REFUSALS for code in codes)


def _answer(ask: Callable[..., Any], *arguments: Any, **options: Any) -> Any:
    """What the SDK's `ask` returns, with an answer it cannot parse raised as one that was lost.

    Whatever the status, it parses the body as JSON, and what stands before the service (a gateway)
    may answer in HTML or with nothing: a bare `ValueError`. Only the SDK's own call goes through
    here, so that one of Eulen's is still a defect."""
    from azure.core.exceptions import ServiceResponseError

    try:
        return ask(*arguments, **options)
    except ValueError as error:
        raise ServiceResponseError("The answer could not be parsed", error=error) from error


class Unconfirmed:
    """Page analyses one document's run may have been billed for without a result (§32.110).

    Counted from the worker threads that read the pages, so under a lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = 0

    def add(self) -> None:
        with self._lock:
            self.count += 1


MINIMUM_WAIT_SECONDS: Final = 1.0
BACKOFF_CEILING_SECONDS: Final = 30.0
"""The wait between attempts when the service states none: one, two, four seconds and so on,
never longer than this. The deadline, not this ceiling, is what bounds the whole."""

HEADING_ROLES: Final[frozenset[str]] = frozenset({"title", "sectionHeading"})
"""The two paragraph roles this engine's labels are trusted for.

**And deliberately only these two.** The service also reports `pageHeader`, `pageFooter` and
`pageNumber` — exactly what §10.3.1 calls page furniture and `chunking.py` discards outright —
and reading them that way was measured over the whole of `eval/ocr/acceptance-v1` before being
believed. It made every case it touched worse: mean text fidelity 0.7551 to 0.7499 and reading
order 0.6100 to 0.6055 across the set, and never once an improvement on any of the eleven
pages where a role fired. The clearest failure is `en-typeset-000`, where a 127-character body
sentence — "BD is structured to serve customers by providing unique solutions..." — is labelled
`pageHeader` and would be deleted from the corpus with nothing failing while it happened.

So the roles that *delete* content are ignored and the roles that only *describe* it are kept:
`BlockKind.HEADING` is metadata on a block that survives chunking either way, and a wrong
heading costs a label while a wrong furniture label costs a paragraph. §10.3.1's discard stays
the structural parser's, where the labels come from a layout model reading a text layer rather
than from OCR over pixels.
"""


def _points(polygon: Sequence[float], scale: float) -> tuple[tuple[float, float], ...]:
    """One Document Intelligence polygon as the `(x, y)` pairs the lane's conversion reads.

    The service reports four corners as eight flat numbers, in the page's own unit with a
    top-left origin. `scale` carries them into the rendered image's pixels: the unit is
    `pixel` for a rasterised page and `inch` for a PDF, and one ratio covers both because it
    is derived from the two widths rather than from the unit's name.

    A tuple rather than a generator, because `rect_from_polygon` reads the points twice —
    once for the x values and once for the y — and a one-shot iterable would silently produce
    an empty second pass and no rectangle at all.
    """
    return tuple((polygon[index] * scale, polygon[index + 1] * scale) for index in range(0, 8, 2))


def _ranges(spans: Sequence[DocumentSpan]) -> tuple[tuple[int, int], ...]:
    """Spans as half-open character ranges over the analysis's own content string."""
    return tuple((span.offset, span.offset + span.length) for span in spans)


def _covers(span: DocumentSpan, ranges: Sequence[tuple[int, int]]) -> bool:
    """Whether `span` starts inside any of `ranges`."""
    return any(start <= span.offset < end for start, end in ranges)


def _kind(role: str | None, in_table: bool) -> BlockKind:
    """The block kind for one paragraph. See `HEADING_ROLES` on the roles not read here."""
    if in_table:
        return BlockKind.TABLE
    if role in HEADING_ROLES:
        return BlockKind.HEADING
    return BlockKind.TEXT


def _mean(scores: Sequence[float]) -> float | None:
    """The mean of what was actually scored, or `None` where nothing was.

    `None` rather than a default, for the reason `parsers.py` gives: §10.3.3's gate 1
    publishes its own precision and recall, and a fabricated confidence would make that
    number a fiction about a real cost model.
    """
    return min(1.0, max(0.0, sum(scores) / len(scores))) if scores else None


def _stated_wait(error: Exception) -> float | None:
    """The wait a refusal asked for, in seconds, or `None` where it named none.

    Azure states it in milliseconds (`retry-after-ms`, `x-ms-retry-after-ms`) or in the
    standard `Retry-After`. Only the millisecond pair is Azure's own; `Retry-After` is read
    by `services.backoff.retry_after_delay`, which is §21.4's one parser for that header — and the
    reason both spellings RFC 9110 permits are honoured here: a delta in seconds **and** an
    HTTP-date. A date used to be read as no stated wait, which is the client discarding an
    instruction the service gave correctly, and §21.4 treats that header as an instruction.

    A header that is present but unreadable is skipped rather than fatal, so a malformed
    milliseconds form beside a correct `Retry-After` still yields the wait that was named.
    Reading both spellings through the shared parser also means the "already elapsed" case
    resolves the same way it does everywhere else in the project: `None`, and therefore the
    bounded exponential backoff rather than an immediate retry at a host that asked to be
    left alone.
    """
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) or {}
    for name in ("retry-after-ms", "x-ms-retry-after-ms"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            return max(0.0, float(value) / 1000.0)
        except (TypeError, ValueError):
            continue
    delay = retry_after_delay(headers.get("Retry-After"))
    return delay.total_seconds() if delay is not None else None


class AzureDocumentIntelligenceEngine:
    """§10.3.4's selected engine, behind the same protocol every candidate implemented.

    One client for the process, because a `DocumentIntelligenceClient` owns a connection pool
    and building one per page would open a pool per page across a scanned corpus. The
    credential is not part of that reuse — see the module docstring on why it is refreshed
    per analysis rather than captured.
    """

    def __init__(
        self,
        *,
        endpoint: str | None,
        credential: CredentialReference,
        handwriting_accepted: bool = False,
        timeout_seconds: float = ANALYSIS_TIMEOUT_SECONDS,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self._endpoint = (endpoint or "").strip()
        self._credential = credential
        self._handwriting_accepted = handwriting_accepted
        self._timeout = timeout_seconds
        self._concurrency = max(1, concurrency)
        self._client: DocumentIntelligenceClient | None = None
        self._key: AzureKeyCredential | None = None
        # The client is shared by a page pool; its construction and the key refresh are the
        # only unsynchronised writes.
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return AZURE_DOCUMENT_INTELLIGENCE_ENGINE

    @property
    def checkpoint_fingerprint(self) -> str:
        """Everything that decides what a reading is, so a checkpointed page is reused only
        by the engine configuration that would produce the same one (`checkpoint.py`)."""
        return f"{self.name}|{ANALYSIS_MODEL}|{API_VERSION}|map{RESULT_MAPPING_VERSION}"

    def available(self) -> bool:
        """Both halves of the configuration and the dependency that reads them (§32.44).

        An endpoint without a key is a half-configuration that would fail on the first
        upload, which is a worse outcome than an image route that was never offered.
        """
        if not self._endpoint or not (self._credential.read() or "").strip():
            return False
        try:
            import azure.ai.documentintelligence  # noqa: F401
        except ImportError:
            return False
        return True

    def handles_handwriting(self) -> bool:
        """Whether §10.3.4's acceptance gate has cleared this engine for handwriting.

        Still configuration rather than a hardcoded `True`, and deliberately so even though
        this engine is the one that cleared the bar: the flag answers from what a run
        recorded, so the day a corpus of real Jordanian handwriting changes the answer, the
        product stops claiming the capability without a code change (§7.6).
        """
        return self._handwriting_accepted

    def _session(self) -> DocumentIntelligenceClient:
        with self._lock:
            return self._session_locked()

    def _session_locked(self) -> DocumentIntelligenceClient:
        from azure.ai.documentintelligence import DocumentIntelligenceClient
        from azure.core.credentials import AzureKeyCredential

        resolved = self._credential.resolve()
        if self._client is None or self._key is None:
            # Data minimisation at the client boundary: azure-core's HTTP logging policy writes
            # request URLs and headers at INFO, so the endpoint — and, on a future SDK, more —
            # would enter Eulen's logs beside the student's page. Silenced here rather than by
            # a global logging change, because it is this client's traffic that must stay out
            # of Eulen's logs. Failures still surface as exceptions carrying a status code and
            # no provider prose (§21.1).
            logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(
                logging.WARNING
            )
            logger.info("Building a Document Intelligence client")
            self._key = AzureKeyCredential(resolved)
            self._client = DocumentIntelligenceClient(
                endpoint=self._endpoint,
                credential=self._key,
                api_version=API_VERSION,
                # The engine retries, not the SDK: azure-core's policy waits out any
                # `Retry-After` uncapped, and `_submit` holds every wait to the page's deadline.
                retry_total=0,
            )
        else:
            self._key.update(resolved)
        return self._client

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        """Read rendered pages into §10.4's schema, one analysis per page, a pool at a time.

        Nothing is remembered between calls; `recognise_stream` with `hooks` is the same read
        with a checkpoint behind it.
        """
        return self.recognise_stream(images, language=language)

    def recognise_stream(
        self,
        images: Iterable[PageImage],
        *,
        language: str | None = None,
        hooks: RecognitionHooks | None = None,
    ) -> ParsedDocument:
        """One analysis per page, the pool kept full from a stream of pages.

        **A page is taken from `images` only when a worker is free to read it.** That is the
        backpressure, and it is what bounds memory: the caller's iterator decides how much it
        renders ahead, and this method never holds more pages than the pool has workers. It is
        also why the pool is as wide as `INGESTION_OCR_CONCURRENCY` says — a caller that handed
        over eight pages at a time capped the pool at eight whatever the setting, and left every
        worker idle behind the slowest page of each group.

        `hooks` records each page's analysis as it is submitted and as it completes, and
        collects an analysis an earlier, interrupted run had already started rather than
        buying the page again (`checkpoint.py`).

        `language` is accepted and deliberately not forwarded. The service takes a `locale`
        hint, and the published measurement was taken without one — the 0.931 Arabic fidelity
        above is what auto-detection produced, and passing an unmeasured parameter would make
        the running system and the report describe different engines. §10.3.4's rule that an
        engine is compared with other engines at one configuration applies to the adopted one
        too.

        A page the service returns nothing for is an empty `ParsedPage` rather than a missing
        one: dropping it would make it indistinguishable from a page nobody scanned. It yields
        no chunk, so `corpus_document_pages` is what records it, flagged `sparse_page` (§32.92).

        **When a page fails, the pages that succeeded were still billed**, and the error says
        how many (`billed_units`): a hosted service does not refund the pages it read before
        the one that failed, and the caller records that spend whether or not the document
        survived. No further page is taken; those already running finish and are counted. The
        same holds when `images` itself fails — a cancelled job, a page that would not render:
        that error is raised, carrying the pages billed up to it.
        """
        if not self._endpoint:
            raise DocumentParseError(self.name, "INGESTION_OCR_ENDPOINT is not set")

        completed: dict[int, tuple[ParsedPage, tuple[str, ...]]] = {}
        order: list[int] = []
        failure: Exception | None = None
        stop = threading.Event()
        unconfirmed = Unconfirmed()
        source = iter(images)
        exhausted = False
        running: dict[Future[tuple[ParsedPage, tuple[str, ...]] | None], int] = {}
        with ThreadPoolExecutor(
            max_workers=self._concurrency, thread_name_prefix="ocr-page"
        ) as pool:
            while True:
                while not exhausted and not stop.is_set() and len(running) < self._concurrency:
                    try:
                        image = next(source)
                    except StopIteration:
                        exhausted = True
                    except Exception as error:
                        failure = error
                        stop.set()
                    else:
                        order.append(image.number)
                        running[pool.submit(self._analyse, image, stop, hooks, unconfirmed)] = (
                            image.number
                        )
                if not running:
                    break
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    number = running.pop(future)
                    try:
                        read = future.result()
                    except Exception as error:
                        if failure is None:
                            failure = error
                            # No page that has not started will: a document that has already
                            # failed is not worth another billed page, and a worker that has
                            # picked one up checks this before it submits.
                            stop.set()
                    else:
                        if read is not None:
                            completed[number] = read
        if failure is not None:
            if isinstance(failure, DocumentParseError):
                failure.billed_units += len(completed)
                failure.estimated_units += unconfirmed.count
            if isinstance(failure, OcrServiceError):
                # An error, because that is what alerts (§25.3): until an operator acts, scans
                # fail and pictures are shown to the model without their text.
                logger.error(
                    SERVICE_DOWN,
                    extra={"ingestion_engine": self.name, "ingestion_failure": failure.reason},
                )
            raise failure

        ordered = [completed[number] for number in order]
        warnings = [warning for _, notes in ordered for warning in notes]
        return ParsedDocument(
            pages=tuple(page for page, _ in ordered),
            engine=self.name,
            born_digital=False,
            page_count=len(order),
            # Deduplicated, order preserved: a warning the service raises on every page of a
            # three-hundred-page scan is one fact about the document, not three hundred lines
            # of ingestion log.
            warnings=tuple(dict.fromkeys(warnings)),
            estimated_ocr_pages=unconfirmed.count,
        )

    def _analyse(
        self,
        image: PageImage,
        stop: threading.Event,
        hooks: RecognitionHooks | None,
        unconfirmed: Unconfirmed,
    ) -> tuple[ParsedPage, tuple[str, ...]] | None:
        """One page, to a result or a `DocumentParseError`, retrying only what can recover.

        `None` for a page that was never started because the document had already failed.

        **The failing worker is what raises the flag**, not the thread collecting results: a
        worker that has just failed picks up the next page at once, and a flag set a moment
        later by the collector would let that one page be read, and billed, for a document that
        is already lost.
        """
        try:
            return self._attempts(image, stop, hooks, unconfirmed)
        except DocumentParseError:
            stop.set()
            raise

    def _attempts(
        self,
        image: PageImage,
        stop: threading.Event,
        hooks: RecognitionHooks | None,
        unconfirmed: Unconfirmed,
    ) -> tuple[ParsedPage, tuple[str, ...]] | None:
        from azure.core.exceptions import AzureError, ServiceRequestError, ServiceResponseError

        recovered = self._recover(image, hooks)
        if recovered is not None:
            return recovered
        attempt = 0
        while True:
            if stop.is_set():
                return None
            attempt += 1
            deadline = monotonic() + self._timeout
            submitted = False
            try:
                poller = self._submit(image, deadline, unconfirmed)
                submitted = True
                self._record_submission(poller, image, hooks)
                result = _answer(poller.result, timeout=max(0.0, deadline - monotonic()))
                # `result(timeout=...)` is not a deadline that raises — the SDK joins its
                # polling thread with that timeout and then returns whatever resource it has,
                # which for an unfinished analysis deserialises into an `AnalyzeResult` with
                # no pages. Unguarded, a hung request would enter a scanned book as a blank
                # page, which is a lie about a page that was never read.
                if not poller.done():
                    # Accepted, so it finishes and is billed whether or not it is read (§32.110).
                    unconfirmed.add()
                    raise OcrServiceError(
                        self.name, f"the analysis did not finish in {self._timeout:.0f}s"
                    )
            except AzureError as error:
                # The provider's own message is discarded rather than propagated (§21.1); the
                # status code is kept because it is what separates an expired key from a
                # throttled account from a page the service refused.
                status = getattr(error, "status_code", None)
                # The service does not say whether an analysis that ended this way is billed:
                # one it accepted, one a `5xx` ended and one whose answer was lost on the way
                # back are each taken to have been (§32.110). A refusal ran nothing.
                # `_submit` counted its own `5xx`.
                if submitted or isinstance(error, ServiceResponseError):
                    unconfirmed.add()
                refused = _refuses_page(error)
                transient = not refused and (
                    status in RETRYABLE_STATUSES
                    or (submitted and status == _FAILED_AFTER_ACCEPTANCE)
                    or isinstance(error, (ServiceRequestError, ServiceResponseError))
                )
                if transient and attempt < PAGE_ATTEMPTS:
                    logger.info(
                        "A page analysis failed transiently; retrying",
                        extra={"ocr_status": status, "ocr_attempt": attempt},
                    )
                    sleep(min(2.0**attempt, 8.0))
                    continue
                detail = f"{type(error).__name__} ({status})" if status else type(error).__name__
                failure = DocumentParseError if refused else OcrServiceError
                raise failure(self.name, detail) from error
            except CredentialError as error:
                # A credential that is set but malformed passes `available()` and fails here.
                # Converted rather than propagated so a misconfigured deployment produces an
                # honest `failed` ingest status instead of a job that retries forever — and
                # the message names the entry point, which is the only thing §21.1 permits it
                # to name.
                raise OcrServiceError(self.name, str(error)) from error

            return self._mapped(result, image, hooks)

    def _mapped(
        self, result: AnalyzeResult, image: PageImage, hooks: RecognitionHooks | None
    ) -> tuple[ParsedPage, tuple[str, ...]]:
        """A finished analysis as a page, and — before anything else can lose it — a checkpoint."""
        warnings = tuple(str(warning.code) for warning in (result.warnings or ()) if warning.code)
        page = self._page(result, image)
        if hooks is not None:
            hooks.completed(image, PageOutcome(page, warnings))
        return page, warnings

    def _record_submission(
        self, poller: Any, image: PageImage, hooks: RecognitionHooks | None
    ) -> None:
        """Remember the analysis' id the moment the service accepted the page.

        Best effort: a poller that names no id (a test double, a future SDK) simply leaves the
        page to be read again, and `hooks` never raises.
        """
        if hooks is None:
            return
        try:
            operation_id = str(poller.details["operation_id"])
        except (AttributeError, KeyError, TypeError):
            return
        hooks.submitted(image, operation_id)

    def _recover(
        self, image: PageImage, hooks: RecognitionHooks | None
    ) -> tuple[ParsedPage, tuple[str, ...]] | None:
        """Collect an analysis an earlier run submitted and did not live to read.

        The service keeps an analysis for 24 hours behind the id it returned. A page whose id
        was recorded is asked about before it is submitted again: if it finished, it was
        already billed, and reading the result costs nothing; if it is still running it is
        waited for within the page's own deadline; if the service has forgotten it, or says it
        failed, the page is read again as if nothing had been recorded. Nothing here can fail a
        page — only the fallback can.
        """
        if hooks is None:
            return None
        operation_id = hooks.resume(image)
        if operation_id is None:
            return None
        result = self._collect(operation_id)
        if result is None:
            logger.info("An earlier analysis could not be collected; reading the page again")
            return None
        logger.info("A page was recovered from an earlier analysis")
        return self._mapped(result, image, hooks)

    def _collect(self, operation_id: str) -> AnalyzeResult | None:
        """The result of analysis `operation_id`, waiting for it while it runs, or `None`."""
        from azure.ai.documentintelligence.models import AnalyzeResult
        from azure.core.exceptions import AzureError
        from azure.core.rest import HttpRequest

        deadline = monotonic() + self._timeout
        url = (
            f"/documentModels/{ANALYSIS_MODEL}/analyzeResults/{quote(operation_id, safe='')}"
            f"?api-version={API_VERSION}"
        )
        while True:
            try:
                response = self._session().send_request(HttpRequest("GET", url))
                if response.status_code != 200:
                    return None
                body = response.json()
            except (AzureError, CredentialError, ValueError):
                return None
            status = str(body.get("status", "")).casefold()
            if status == "succeeded":
                analysed = body.get("analyzeResult")
                return AnalyzeResult(analysed) if isinstance(analysed, dict) else None
            if status not in {"notstarted", "running"}:
                return None
            if monotonic() + RESULT_POLL_SECONDS >= deadline:
                return None
            sleep(RESULT_POLL_SECONDS)

    def _request(self, image: PageImage) -> Any:
        """The one body this engine ever sends: a page's own pixels.

        **Data minimisation, in one place so it can be read.** The hosted-OCR decision is
        conditional on sending only what the operation needs, and what it needs is the image and
        the pinned model. There is deliberately no filename, no document title, no student or
        document identifier, no `locale` hint, no page range and no URL — a URL would move the
        page into the provider's storage rather than into the scope of one analysis. A change
        that wanted to add any of those has to come here and say so, and
        `tests/eulen/knowledge/ingestion/test_azure_ocr.py` asserts that what is sent is exactly
        the page's bytes.
        """
        from azure.ai.documentintelligence.models import AnalyzeDocumentRequest

        return AnalyzeDocumentRequest(bytes_source=self._service_image(image))

    def _service_image(self, image: PageImage) -> bytes:
        """The page's pixels as the service accepts them: unchanged, or — where a side is over
        `MAXIMUM_SIDE_PIXELS` — shrunk until the long side fits, proportions kept.

        **Only the bytes that leave the process are resized.** The page Eulen retains (`page/`),
        the one a student sees behind a citation, and every coordinate this engine stores stay at
        full size, because `_scale` derives the ratio from the width the service *reports*
        against the width of the page it was given: the service answers in the shrunk image's
        pixels, and the ratio carries them back. A page that fits is returned byte-for-byte, so
        every measurement taken on this engine still describes it and nothing is re-encoded that
        did not have to be.

        A page whose short side is under `MINIMUM_SIDE_PIXELS` — as sent, or once the long side has
        been brought within the limit — is not an image the service can read at any size, and
        fails here with an honest message rather than as a refusal after the upload.
        """
        longest = max(image.width, image.height)
        ratio = min(1.0, MAXIMUM_SIDE_PIXELS / longest)
        width = max(1, round(image.width * ratio))
        height = max(1, round(image.height * ratio))
        if min(width, height) < MINIMUM_SIDE_PIXELS:
            raise DocumentParseError(
                self.name,
                f"the page is {image.width}x{image.height}, and the service reads no image whose "
                f"side is under {MINIMUM_SIDE_PIXELS} pixels once none is over "
                f"{MAXIMUM_SIDE_PIXELS}",
            )
        if ratio == 1.0:
            return image.content

        from PIL import Image

        with Image.open(io.BytesIO(image.content)) as opened:
            reduced = opened.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        reduced.save(buffer, format="PNG")
        logger.info(
            "A page was reduced to the service's side limit",
            extra={
                "ocr_original_pixels": [image.width, image.height],
                "ocr_sent_pixels": [width, height],
            },
        )
        return buffer.getvalue()

    def _submit(self, image: PageImage, deadline: float, unconfirmed: Unconfirmed) -> Any:
        """Start one page's analysis, waiting out throttling only while the deadline allows.

        A retryable refusal is retried after the wait the service stated, or after a backoff
        where it stated none. The moment the next wait would pass the page's deadline, the page
        fails with a `DocumentParseError` naming the status — a worker is never held longer
        than `timeout_seconds`, whatever the service asks for. Any other refusal propagates to
        `recognise`, which reports it the same way it always has.
        """
        from azure.core.exceptions import HttpResponseError

        request = self._request(image)
        attempt = 0
        while True:
            client = self._session()
            try:
                return _answer(client.begin_analyze_document, ANALYSIS_MODEL, request)
            except HttpResponseError as error:
                status = getattr(error, "status_code", None)
                if status is not None and status >= SERVER_ERROR:
                    # Whether the service billed a submission a `5xx` ended is not documented,
                    # so it is counted (§32.110). Throttling ran nothing.
                    unconfirmed.add()
                if status not in RETRYABLE_STATUSES:
                    raise
                stated = _stated_wait(error)
                wait = max(
                    MINIMUM_WAIT_SECONDS,
                    stated if stated is not None else min(BACKOFF_CEILING_SECONDS, 2.0**attempt),
                )
                attempt += 1
                if wait >= deadline - monotonic():
                    raise OcrServiceError(
                        self.name,
                        f"{type(error).__name__} ({status}): throttled, and waiting {wait:.0f}s "
                        f"more would pass the {self._timeout:.0f}s analysis deadline",
                    ) from error
                logger.info(
                    "Document Intelligence throttled a page; retrying",
                    extra={"ocr_status": status, "ocr_wait_seconds": wait},
                )
                sleep(wait)

    def _page(self, result: AnalyzeResult, image: PageImage) -> ParsedPage:
        """One analysed page as §10.4 stores it.

        Paragraphs rather than lines, because a paragraph is the unit that carries a role and
        a reading-order position — the two things §10.3.1 and §10.4 need and a line does not
        have. Lines are the fallback for a page the layout model returned no paragraph for,
        which is a page with text on it either way.
        """
        analysed = next(iter(result.pages or ()), None)
        if analysed is None:
            return ParsedPage(number=image.number)

        scale = self._scale(analysed, image)
        words = tuple(analysed.words or ())
        tables = _ranges([span for table in (result.tables or ()) for span in (table.spans or ())])

        blocks: list[ParsedBlock] = []
        for paragraph in result.paragraphs or ():
            body = (paragraph.content or "").strip()
            if not body:
                continue
            regions = paragraph.bounding_regions or ()
            polygon = regions[0].polygon if regions else None
            rect = (
                rect_from_polygon(_points(polygon, scale), image)
                if polygon is not None and len(polygon) >= 8
                else None
            )
            spans = _ranges(paragraph.spans or ())
            blocks.append(
                ParsedBlock(
                    text=body,
                    kind=_kind(
                        paragraph.role,
                        any(_covers(span, tables) for span in (paragraph.spans or ())),
                    ),
                    page=image.number if rect is not None else None,
                    bbox=rect,
                    confidence=_mean(
                        [float(word.confidence) for word in words if _covers(word.span, spans)]
                    ),
                )
            )

        if not blocks:
            blocks = self._lines(analysed, image, scale)

        return ParsedPage(
            number=image.number,
            blocks=tuple(blocks),
            # The page's confidence is the mean of its words', which is what the service
            # actually reports: there is no page-level score, and reporting the minimum would
            # let one smudged word condemn a clean page.
            confidence=_mean([float(word.confidence) for word in words]),
        )

    def _lines(self, analysed: DocumentPage, image: PageImage, scale: float) -> list[ParsedBlock]:
        """The fallback granularity: text the layout model found but grouped into nothing."""
        blocks: list[ParsedBlock] = []
        for line in analysed.lines or ():
            body = (line.content or "").strip()
            if not body:
                continue
            polygon = line.polygon
            rect = (
                rect_from_polygon(_points(polygon, scale), image)
                if polygon is not None and len(polygon) >= 8
                else None
            )
            blocks.append(
                ParsedBlock(
                    text=body,
                    page=image.number if rect is not None else None,
                    bbox=rect,
                )
            )
        return blocks

    def _scale(self, analysed: DocumentPage, image: PageImage) -> float:
        """The ratio carrying the service's coordinate space into the rendered image's.

        Derived from the two widths rather than from `page.unit`, so `pixel` and `inch` need
        no separate branch and a service that ever reports a third unit is still correct.
        """
        width = float(analysed.width or 0.0)
        return image.width / width if width > 0.0 else 1.0


__all__ = [
    "ANALYSIS_MODEL",
    "ANALYSIS_TIMEOUT_SECONDS",
    "API_VERSION",
    "AZURE_DOCUMENT_INTELLIGENCE_ENGINE",
    "HEADING_ROLES",
    "MAXIMUM_SIDE_PIXELS",
    "MINIMUM_SIDE_PIXELS",
    "RESULT_MAPPING_VERSION",
    "RETRYABLE_STATUSES",
    "SERVICE_DOWN",
    "AzureDocumentIntelligenceEngine",
    "OcrServiceError",
]
