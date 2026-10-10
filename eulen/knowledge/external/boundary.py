"""The retrieval-side choke point: the one function every externally fetched byte passes
through before it can become model-consumable text (§10.9, §21.3, §21.4, §32.60).

## Model Experience

**Model-visible text:** none of its own — this module authors no strings. What it decides
is *how much of somebody else's text* reaches the model: it is the only route by which an
externally fetched page becomes a passage, and `trafilatura`'s extraction plus
`CHUNK_TARGET_CHARACTERS` set the volume. Every external passage rendered by
`knowledge/passages.py` was sized here.

**Token effect:** the largest single lever on a grounded turn's cost, and it points
downwards. `trafilatura` measures F-score 0.924 / precision 0.906 on a 990-document
benchmark, and what it removes is navigation, cookie banners, related-article rails and
footers — plausibly **40–70% of a fetched article's tokens** (§10.9). A chunk is capped at
1,400 characters (~350 English tokens), and `retrieval_top_k` caps how many reach a turn, so
the external contribution is bounded at roughly 2,000–3,000 tokens rather than by whatever a
page happened to weigh. Running naive tag-stripping instead would multiply that by two to
three on the same pages.

**KV cache effect:** none directly, and that is a property of where the output lands rather
than of this module. Passages enter region B's per-turn message, which sits *after* the
stable prefix precisely so that content varying per turn cannot invalidate it (§32.29). This
module never emits into region A and never into the student-knowledge snapshot.

---

**§21.4 fixes the order and this module is the only place it exists:**

```
fetch → anti-bot / block gate → sanitize → trafilatura → chunk
```

Not a convention, and not a sequence each caller assembles. §32.60's whole decision is *one*
choke point, and a second route to the model — a rung that extracted its own HTML, a cache
that stored raw bytes, a "just this once" path for a source that seemed trustworthy — is the
entire exposure the decision closes. So the modules around this one are shaped to make the
bypass unavailable rather than merely discouraged: `fetch.py` returns a raw response nothing
downstream will accept, `cache.py` stores only what this module returned, and
`materialise.py` writes chunks rather than text.

**`trafilatura` is the cheapest token lever identified anywhere in the research** (§10.9).
F-score 0.924 and precision 0.906 on a 990-document benchmark, where the difference against
naive tag-stripping is navigation, cookie banners, related-article rails and footers —
plausibly 40–70% of a fetched article's tokens, every one of which would otherwise compete
against retrieval and memory inside the same 256K budget (§8.1). It runs at `favor_precision`
because the failure that matters here is not a missing paragraph, it is a nav menu the model
quotes as though it were a source.

**A blocked page raises and has no text at all** (§21.4, §10.11). Returning content with a
`blocked=True` flag would be a flag somebody eventually forgets to read, and the cost of
forgetting is a Cloudflare interstitial cited as a grounded source — which §10.12's enforcer
would happily *verify*, because the quote genuinely is a literal substring of what was
retrieved. Every guarantee downstream is a guarantee about faithfulness to a source; none of
them notices that the source is a robot detector. So the type system carries it: no
`ExtractedDocument` exists for a page that failed the gate.

**What counts as a page is decided before the bytes are read** (`disposition`, 2026-10-10).
The gate used to look at the status only to find blocks, and at nothing about the body's type,
so anything that was not a block became a document if it had two hundred characters in it: a
real PDF fetched by the cheap rung came out as 439 characters of compressed-stream noise
(`readable_text` measured 1,036,855 "characters" in it, so it did not even escalate), and a
`404`, `410` or `500` page with a paragraph of apology text was grounded on, cached and shared
across students. Both are the same defect — the pipeline answered *"can I get text out of
this?"* when the question is *"is this a page, and did the origin say it was there?"* — and
both are closed at the one place every byte passes. A response is a page only if its status is
a success and its body is markup or plain text; a PDF is recognised as one (so the ladder can
send it to the rung that parses PDFs), and a status that says the page is absent or broken is
`empty`, not a document.

**Chunking is part of the pipeline, not after it** (§21.4's last stage). External passages
must be real `corpus_chunks` rows before they can be cited — `message_citations.chunk_id` is
a foreign key and §10.12 verifies against the stored chunk — so text that stopped short of
chunks would be text that can ground nothing.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, NoReturn

import trafilatura

from eulen.knowledge.external import antibot, sanitize
from eulen.knowledge.external.antibot import BlockVerdict

logger = logging.getLogger(__name__)

CHUNK_TARGET_CHARACTERS: Final = 1_400
"""How long an external chunk aims to be, in characters.

Roughly 350 English tokens, and the unit that matters is the *citation*: §10.12 verifies a
quoted span against the chunk it cites, and §6.2 promises the student the passage rather
than the title. A chunk far larger than this makes "here is where the claim came from" a
page of prose; one far smaller splits the sentence a quotation needs to be a literal
substring of, which turns a true citation into a verification failure and pays for a
corrective regeneration out of Eulen's own pocket (§18.9 Group B).

Characters rather than tokens because the split happens before anything has been tokenised
and because the corpus is bilingual: a token budget calibrated on English would cut Arabic
chunks to a different real length, and §22.1 does not permit one language's chunks to be
systematically shorter than the other's.
"""

CHUNK_OVERLAP_CHARACTERS: Final = 150
"""How much of the previous chunk each chunk repeats.

Overlap exists for the citation guarantee rather than for recall. A claim that straddles a
boundary is quotable from neither side without it, and the model — reading two adjacent
chunks — will write the sentence it saw, which then matches no single chunk and fails
§10.12. A little over a sentence of overlap makes the straddling case quotable from the
later chunk.
"""

MINIMUM_CHUNK_CHARACTERS: Final = 120
"""Below this, a trailing fragment is folded into its predecessor rather than kept.

A forty-character chunk is a heading or a caption. It ranks badly, it grounds nothing, and
as a separate `corpus_chunks` row it is a citable passage that cannot support a citation.
"""

MAXIMUM_TITLE_CHARACTERS: Final = 300
"""The longest document title that reaches a citation.

Three hundred characters is a long scholarly title with its subtitle; a title past it is a
paragraph, and the passage header the model reads above every chunk is not the place for one.
Whitespace is collapsed on the way, so a title cannot spread over lines the passage block
reads as structure."""

MINIMUM_DOCUMENT_CHARACTERS: Final = 200
"""The least extracted text a fetch must yield to count as a document.

Below this the fetch produced no material, which is `empty` rather than `error` — the origin
answered and had nothing usable. Distinct from `antibot.INTEGRITY_TEXT_FLOOR`, which
describes the same shortfall on a *large* response and means something quite different:
there, the page had plenty to say and said none of it to Eulen, which is a block.
"""

_PARAGRAPH: Final = re.compile(r"\n{2,}")


class BlockedContentError(RuntimeError):
    """A fetched response was a block or a challenge and has no usable content (§21.4).

    Raised rather than returned, so no code path can hold text from a page that failed the
    gate. Carries the verdict because §10.11's caller has to record *why* — a `structural`
    verdict on one host is rate limiting, an `integrity` verdict across many is a fetch rung
    that has stopped rendering, and a `not_checked` row that said only "blocked" would make
    those indistinguishable in §25.3.
    """

    def __init__(self, url: str, verdict: BlockVerdict) -> None:
        self.url = url
        self.verdict = verdict
        super().__init__(f"{url} was blocked ({verdict.tier}): {verdict.detail}.")


class Disposition(StrEnum):
    """What a response is, before anyone tries to read it (§21.4, §10.11).

    Five answers, because they lead to five different things: only `READABLE` goes on to the
    block gate and the extractor; `PDF` is a document the cheap rung cannot read but the
    hosted parser can; `GONE` is the origin saying the page does not exist, which is a fact
    about the page worth remembering for a short while (`cache.mark_removed`); `FAILED` is any
    other status that is not a page; and `UNSUPPORTED` is a body that is not markup or text at
    all.
    """

    READABLE = "readable"
    PDF = "pdf"
    GONE = "gone"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


MARKUP_CONTENT_TYPES: Final[frozenset[str]] = frozenset(
    {"text/html", "application/xhtml+xml", "text/plain"}
)
"""The declared types whose body can be a page. `text/plain` is here because plain text is
what a surprising number of academic hosts serve for a readable document, and `trafilatura`
handles it; JSON, XML, feeds, images and `application/octet-stream` are not pages, whatever
they contain."""

PDF_CONTENT_TYPES: Final[frozenset[str]] = frozenset({"application/pdf", "application/x-pdf"})

PDF_MAGIC: Final = "%PDF-"
"""A PDF begins with this, whatever the server called it. Checked on the body as well as the
header because a mislabelled PDF (`text/html`, or none) is common and is exactly the case a
header-only check lets through."""

_SNIFF_CHARACTERS: Final = 4_096
"""How much of a body is inspected to decide whether it is binary. Binary formats announce
themselves in their first block; reading further would cost the common case for nothing."""

_BINARY_CONTROL_RATIO: Final = 0.01
"""Above this share of C0 control characters (tab, newline, carriage return and form feed
excepted) in the sniffed block, a body is binary. Markup and prose have none; a compressed
stream is dense with them. One percent is two orders of magnitude from either."""

BYTE_ORDER_AND_WHITESPACE: Final = "\ufeff \t\r\n"
"""What may precede `%PDF-` without it being any less a PDF: a byte-order mark and whitespace."""

_CONTROLS: Final = frozenset(chr(code) for code in range(0x20)) - frozenset("\t\n\r\f")


def header_value(headers: Mapping[str, str], name: str) -> str | None:
    """A response header by case-insensitive name, because HTTP header names are."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return None


def media_type(headers: Mapping[str, str]) -> str | None:
    """The `Content-Type` as a bare lower-case `type/subtype`, parameters dropped."""
    declared = header_value(headers, "content-type")
    if declared is None:
        return None
    bare = declared.split(";", 1)[0].strip().lower()
    return bare or None


def _looks_binary(body: str) -> bool:
    sample = body[:_SNIFF_CHARACTERS]
    if not sample:
        return False
    controls = sum(1 for character in sample if character in _CONTROLS)
    return controls / len(sample) > _BINARY_CONTROL_RATIO


def disposition(response: RawResponse) -> Disposition:
    """Whether `response` is a page, and if not, what it is instead (§21.4, §10.11).

    Status first: the block statuses are the gate's business and are handled before this is
    asked, so what reaches here as an error is an honest one. `404` and `410` are the origin
    saying the page is not there; every other `4xx` and `5xx` is a failure to serve it; a
    `204`, `205` or a redirect that was not followed has no body worth reading.

    Then the body. A declared PDF, or a body that starts `%PDF-` whatever it was declared as,
    is a PDF. A declared type outside `MARKUP_CONTENT_TYPES` is unsupported. A type that is
    absent — which is every response from the hosted rungs, whose transport reports no headers
    — is judged on the body alone, as is a markup type whose body is binary (a mislabelled
    download).
    """
    status = response.status
    if status in (404, 410):
        return Disposition.GONE
    if status >= 400:
        return Disposition.FAILED
    if status in (204, 205) or 300 <= status < 400:
        return Disposition.FAILED
    declared = media_type(response.headers)
    body_start = response.body.lstrip(BYTE_ORDER_AND_WHITESPACE)
    if declared in PDF_CONTENT_TYPES or body_start.startswith(PDF_MAGIC):
        return Disposition.PDF
    if declared is not None and declared not in MARKUP_CONTENT_TYPES:
        return Disposition.UNSUPPORTED
    if _looks_binary(response.body):
        return Disposition.UNSUPPORTED
    return Disposition.READABLE


@dataclass(frozen=True, slots=True)
class RawResponse:
    """What a fetch rung produces, before the gate has seen it.

    **Deliberately not usable as content.** It carries no `text` property and no method that
    yields prose, so a caller holding one cannot accidentally put a page in front of a model
    — the only way forward is `extract`, which is the choke point. That is §32.60 expressed
    in the type rather than in a comment nobody reads twice.
    """

    url: str
    status: int
    headers: Mapping[str, str]
    body: str
    rung: str
    """Which rung of §32.43's ladder produced this, for telemetry and for the escalation
    decision. A name rather than an index, because the ladder is configuration."""

    change_status: str | None = None
    """Firecrawl's `changeTracking` verdict where the fetch came from Firecrawl (§10.10);
    `None` from the rungs that have no such signal to report."""

    unavailable: tuple[str, ...] = ()
    """The rungs the ladder wanted for this fetch and was refused: configured, but declined by
    the billing meter or past Eulen's own vendor ceiling. Empty for a fetch that was refused
    nothing — including one that needed a rung the deployment simply does not have, which is
    a fact about the deployment and not a refusal.

    Carried on the response because it is the only way a caller can tell two unusable
    responses apart — a page that has nothing, and a page a rung Eulen did not have could have
    read — and §10.11 and §14.3 both forbid reporting the second as the first."""


@dataclass(frozen=True, slots=True)
class ExtractedDocument:
    """A fetched page that passed the gate, was sanitised, extracted and chunked.

    The only type in this package that carries model-consumable text, and it can be
    constructed only by `extract` below.
    """

    url: str
    title: str
    text: str
    chunks: tuple[str, ...] = field(default_factory=tuple)
    rung: str = ""
    change_status: str | None = None

    @property
    def content_hash(self) -> str:
        """SHA-256 of the extracted text — §10.10's local confirmation of `changeTracking`.

        Over the extracted text rather than the raw response, deliberately. A page whose
        advertisement rotated on every request has a different body every time and identical
        content; hashing the response would make every fetch a change and re-chunk and
        re-embed a document that did not move.
        """
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def chunk_text(text: str) -> tuple[str, ...]:
    """§21.4's last stage: prose into citable units.

    Splits on paragraph boundaries first and only packs across them, so a chunk boundary
    falls where the document already had one wherever that is possible. Paragraphs are what
    an author decided belong together, and a fixed-width window that ignored them would cut
    mid-argument far more often than not.

    A single paragraph longer than the target is split on character count rather than left
    whole: an unbroken wall of text is common in extracted HTML, and a chunk that is the
    whole document ranks against every query equally and cites nothing precisely.
    """
    cleaned = text.strip()
    if not cleaned:
        return ()

    units: list[str] = []
    for paragraph in _PARAGRAPH.split(cleaned):
        stripped = paragraph.strip()
        if not stripped:
            continue
        if len(stripped) <= CHUNK_TARGET_CHARACTERS:
            units.append(stripped)
            continue
        start = 0
        while start < len(stripped):
            units.append(stripped[start : start + CHUNK_TARGET_CHARACTERS].strip())
            start += CHUNK_TARGET_CHARACTERS - CHUNK_OVERLAP_CHARACTERS

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + len(unit) + 2 <= CHUNK_TARGET_CHARACTERS:
            current = f"{current}\n\n{unit}"
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)

    if len(chunks) > 1 and len(chunks[-1]) < MINIMUM_CHUNK_CHARACTERS:
        # A trailing fragment is folded back rather than dropped: it is real text from the
        # document, and §10.3.3's flag-rather-than-delete discipline says suspect content is
        # resolved at the retrieval boundary rather than discarded at parse time.
        tail = chunks.pop()
        chunks[-1] = f"{chunks[-1]}\n\n{tail}"
    return tuple(chunks)


def extract(response: RawResponse) -> ExtractedDocument | None:
    """§21.4's pipeline, in §21.4's order. The only route from bytes to text.

    Returns `None` where the page was reached and yielded nothing usable — `empty` in
    §10.11's vocabulary, and a genuinely different fact from the block that raises. That
    covers a status that is not a page (`disposition`), a body that is not markup, and a
    page that extracts to less than `MINIMUM_DOCUMENT_CHARACTERS`. Raises
    `BlockedContentError` where the gate fired, because a block says nothing about whether
    the material exists and must never be reported as absence (§32.44).

    The order inside the gate is cheapest first and body last: the status and vendor headers
    (`antibot.structural`), then what the response *is* (`disposition`), and only then the two
    tiers that read the body — because running a regular expression over a megabyte of
    compressed stream to learn that it is not a page is the cost the order exists to avoid.
    """
    structural = antibot.structural(response.status, response.headers)
    if structural.blocked:
        _blocked(response, structural)
    kind = disposition(response)
    if kind is not Disposition.READABLE:
        logger.info(
            "Fetched response is not a page and yields no document",
            extra={
                "fetch_rung": response.rung,
                "fetch_disposition": kind.value,
                "fetch_status": response.status,
                "fetch_content_type": media_type(response.headers),
            },
        )
        return None
    verdict = antibot.detect(status=response.status, headers=response.headers, html=response.body)
    if verdict.blocked:
        _blocked(response, verdict)

    sanitised = sanitize.sanitize(response.body)
    if not sanitised:
        return None

    # `trafilatura` deletes every format character, including the ones Arabic and Persian are
    # written with (`sanitize.py`); they cross it as tokens and come back afterwards.
    protected, key = sanitize.protect_orthography(sanitised)
    extracted = trafilatura.extract(
        protected,
        url=response.url,
        # Precision over recall: a missing paragraph costs an answer some depth, while a
        # retained navigation rail is text the model may quote as though it were a source.
        favor_precision=True,
        # Comments are other people's text on someone else's page — the least attributable
        # material on the web, and §21.3 already treats the page itself as untrusted.
        include_comments=False,
        # Tables carry the numbers a science or economics answer is actually about, and
        # dropping them would silently make Eulen worse at exactly the questions where a
        # citation matters most.
        include_tables=True,
        include_images=False,
        include_links=False,
        output_format="txt",
    )
    if extracted is None:
        return None

    text = sanitize.strip_invisible_characters(sanitize.restore_orthography(extracted, key)).strip()
    if len(text) < MINIMUM_DOCUMENT_CHARACTERS:
        return None

    return ExtractedDocument(
        url=response.url,
        title=_title(sanitised, response.url),
        text=text,
        chunks=chunk_text(text),
        rung=response.rung,
        change_status=response.change_status,
    )


def _blocked(response: RawResponse, verdict: BlockVerdict) -> NoReturn:
    logger.info(
        "Fetched response was blocked and will not enter context",
        extra={
            "fetch_rung": response.rung,
            "block_tier": verdict.tier.value if verdict.tier is not None else None,
            "block_detail": verdict.detail,
        },
    )
    raise BlockedContentError(response.url, verdict)


def _title(html: str, url: str) -> str:
    """What a citation will name this document (§10.12, §6.2).

    Falls back to the URL rather than to a placeholder, because `corpus_documents.title` is
    non-null precisely so a passage a student cannot attribute never exists — and "Untitled"
    attributes nothing while the URL at least says where the claim came from.

    Invisible characters are stripped from the title too, with the orthographic ones carried
    across the metadata extractor exactly as in the body, and the result is bounded:
    a title is model-visible text rendered above every passage and to the student beneath the
    answer, so it is exactly as much of an injection surface as the body, and a page's `<h1>`
    is as long as the page's author likes.
    """
    protected, key = sanitize.protect_orthography(html)
    try:
        metadata = trafilatura.extract_metadata(protected)
    except Exception:
        metadata = None
    candidate = getattr(metadata, "title", None) if metadata is not None else None
    if isinstance(candidate, str):
        title = sanitize.strip_invisible_characters(
            sanitize.restore_orthography(candidate, key)
        ).strip()
        if title:
            return _bounded_title(title)
    return url


def _bounded_title(title: str) -> str:
    collapsed = " ".join(title.split())
    if len(collapsed) <= MAXIMUM_TITLE_CHARACTERS:
        return collapsed
    return collapsed[: MAXIMUM_TITLE_CHARACTERS - 1].rstrip() + "\u2026"


def extract_all(responses: Sequence[RawResponse]) -> tuple[ExtractedDocument, ...]:
    """`extract` over several responses, dropping the ones that yielded nothing.

    A block on one page does not fail the batch: §10.1.1 makes an unavailable source a
    skipped rung rather than a failed process, and the same logic holds one level down —
    three usable results out of five is three usable results, and refusing them because a
    fourth was behind a challenge would let any origin veto a turn by serving one.
    """
    documents: list[ExtractedDocument] = []
    for response in responses:
        try:
            document = extract(response)
        except BlockedContentError:
            continue
        if document is not None:
            documents.append(document)
    return tuple(documents)


__all__ = [
    "CHUNK_OVERLAP_CHARACTERS",
    "CHUNK_TARGET_CHARACTERS",
    "MARKUP_CONTENT_TYPES",
    "MAXIMUM_TITLE_CHARACTERS",
    "MINIMUM_CHUNK_CHARACTERS",
    "MINIMUM_DOCUMENT_CHARACTERS",
    "PDF_CONTENT_TYPES",
    "BlockedContentError",
    "Disposition",
    "ExtractedDocument",
    "RawResponse",
    "chunk_text",
    "disposition",
    "extract",
    "extract_all",
    "header_value",
    "media_type",
]
