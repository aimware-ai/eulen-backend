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
1,400 characters (~350 English tokens) and closes at the end of a paragraph, list item or
table row where it holds one, and `retrieval_top_k` caps how many reach a turn, so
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

**And when that pass finds nothing, the page is read again for recall** (2026-10-10, §32.82).
Precision is the right default and the wrong last word: on 282 real pages it returned nothing
for 25 that a person could read — a financial-reference site's articles, a link aggregator, two
Arabic news sites — and every one of them was an article whose markup the precision heuristics
did not recognise. `trafilatura`'s own recall mode read 21 of them (the other four were
JavaScript shells), at a cost of a few more navigation lines per document (short-line share
9.0% → 10.5%) and no change to any page the first pass had already read. The practice is
Firecrawl's — main content first, the whole page when that is empty — expressed with the
extractor Eulen already trusts, and it is the free answer to what used to be a paid
escalation.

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
a success and its body is markup or plain text; a PDF is recognised as one (so the ladder
can read its text layer, or send a scan to the rung that can OCR it), and a status that says
the page is absent or broken is `empty`, not a document.

**Chunking is part of the pipeline, not after it** (§21.4's last stage). External passages
must be real `corpus_chunks` rows before they can be cited — `message_citations.chunk_id` is
a foreign key and §10.12 verifies against the stored chunk — so text that stopped short of
chunks would be text that can ground nothing.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, NoReturn

import trafilatura
from lxml.html import document_fromstring
from trafilatura.metadata import examine_meta, extract_title

from eulen.knowledge.external import antibot, sanitize
from eulen.knowledge.external.antibot import BlockVerdict
from eulen.knowledge.text import word_boundaries, word_boundary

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
"""How much of the previous chunk a chunk repeats, where one paragraph runs on into both.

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


class UnreadablePageError(RuntimeError):
    """A fetched page was refused rather than read: too large or too deeply built to read within
    bounds (`sanitize.MAX_ELEMENTS`, `sanitize.MAX_NESTING`), or it held its reader past the
    deadline (`reader.MarkupReader`).

    Neither a block nor an absence: the page may well hold what was asked for, and Eulen chose
    not to spend more on reading it. Raised, like a block, so no code path can treat it as a
    page with nothing on it.
    """

    def __init__(self, url: str, reason: str) -> None:
        self.url = url
        self.reason = reason
        super().__init__(f"{url} was not read: {reason}.")


class Disposition(StrEnum):
    """What a response is, before anyone tries to read it (§21.4, §10.11).

    Five answers, because they lead to five different things: only `READABLE` goes on to the
    block gate and the extractor; `PDF` is a document that is read from its text layer
    (`pdf.read_text_layer`), or by the hosted parser where it has none; `GONE` is the origin
    saying the page does not exist, which is a fact about the page worth remembering for a
    short while (`cache.mark_removed`); `FAILED` is any other status that is not a page; and
    `UNSUPPORTED` is a body that is not markup or text at all.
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
    """The `Content-Type` as a bare lower-case `type/subtype`, parameters dropped.

    The last one, as a browser reads it, where a server sent the header twice: the transport
    joins the two with a comma.
    """
    declared = header_value(headers, "content-type")
    if declared is None:
        return None
    bare = declared.rsplit(",", 1)[-1].split(";", 1)[0].strip().lower()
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

    payload: bytes = field(default=b"", repr=False, compare=False)
    """The undecoded body of a response that is not text — a PDF the cheap rung downloaded —
    for the ladder to read locally (`pdf.read_text_layer`). Empty for every markup response,
    and emptied again once it has been read: a few megabytes of bytes are not carried further
    than the decision they exist for."""

    parsed: ParsedText | None = field(default=None, repr=False, compare=False)
    """Text a local reader already took out of a non-markup body (a PDF's text layer). It is
    still untrusted and still enters context only through `extract`, which strips what every
    fetched text is stripped of; it skips only the stages whose input is markup."""

    judgement: Judgement | None = field(default=None, repr=False, compare=False)
    """`assess`'s answer for this exact response, kept so that the ladder, which has to know
    whether the page was readable in order to decide whether to climb, and the caller, which
    has to read it, do not each pay for the same extraction."""


@dataclass(frozen=True, slots=True)
class ParsedText:
    """Text a local reader extracted from a body that is not markup (§32.82)."""

    text: str
    title: str | None = None
    pages: int = 0
    """How many pages the document has, for telemetry; zero where the format has none."""

    complete: bool = True
    """Whether the reader vouches for the text as the document's content. `False` is a partial
    read — a scan with a few text pages — and tells the ladder to climb to a rung that can do
    better while keeping this as the fallback."""


@dataclass(frozen=True, slots=True)
class Judgement:
    """What the pipeline made of one response: a document, a block, a refusal, or nothing.

    Outcomes as a value rather than as a return and a raise, so that the fetch ladder can ask
    the question "was this page readable?" — the question its third escalation signal is —
    without catching exceptions, and without extracting twice. `extract` is this, unwrapped.
    """

    document: ExtractedDocument | None = None
    blocked: BlockVerdict | None = None
    refused: str | None = None
    """Why the page was not read (`UnreadablePageError`), or `None` where it was."""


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

    **It is split at the end of a line wherever the window holds one.** Blank lines are a PDF's
    and an abstract's; an extracted page has none, and a single newline ends each of its
    paragraphs, list items and table rows. In hard-wrapped text the newline falls inside a
    sentence instead, so a cut there still repeats what the overlap reaches, in whole lines.

    **Both edges of every unit are moved to a word boundary** — `word_boundaries` in
    `knowledge.text`, the same rule the corpus chunker cuts by. A cut at a character count
    lands inside a word about as often as not, and a unit is joined to its neighbour with a
    blank line below — which `comparable` reads as a space — so the chunk would hold the word
    broken in two, and a model quoting the word the page printed would fail §10.12 over a
    string the page never contained.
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
        boundaries = word_boundaries(stripped)
        start = stop = 0
        while stop < len(stripped):
            # Both edges snap to a word boundary inside their own window, or fall where the
            # window holds none — `_last_break`'s rule at the corpus chunker. `begin` may reach
            # back only as far as the overlap the next stride re-reads: further back and the
            # unit re-covers text the stride already advanced past, `stop` lands at or before
            # it, and the run between those two cuts is dropped without ever being emitted.
            begin = word_boundary(
                stripped, boundaries, start, after=start - CHUNK_OVERLAP_CHARACTERS
            )
            fresh = stop + MINIMUM_CHUNK_CHARACTERS
            stop = word_boundary(stripped, boundaries, begin + CHUNK_TARGET_CHARACTERS, after=begin)
            line = 0
            if stop < len(stripped):
                # The last line to end in the window, unless all it adds is a fragment.
                line = stripped.rfind("\n", fresh, stop) + 1
                stop = line or stop
            if unit := stripped[begin:stop].strip():
                units.append(unit)
            # Never past where this unit actually closed. A unit that stopped at a boundary
            # short of the target has not covered what a full-length stride would skip over —
            # and a run with no boundary inside the target closes there for exactly that reason.
            start = min(start + CHUNK_TARGET_CHARACTERS - CHUNK_OVERLAP_CHARACTERS, stop)
            if line:
                # Only whole lines are repeated, those that begin in the overlap: none of a
                # paragraph longer than it, and none ahead of a last fragment, which the fold
                # below would print twice.
                remainder = len(stripped) - MINIMUM_CHUNK_CHARACTERS
                start = stripped.find("\n", start - 1, remainder) + 1 or stop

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


def largest_chunk_characters() -> int:
    """The longest chunk `chunk_text` can produce, in characters — a true ceiling.

    Packing holds every chunk at `CHUNK_TARGET_CHARACTERS`, separators counted; the only
    thing that can push a chunk past it is the fold at the end, which appends a
    `MINIMUM_CHUNK_CHARACTERS`-short tail behind a two-character separator. Both constants
    are fixed here rather than settings, so this bound is fixed too — unlike the corpus
    chunker's, which follows `ingestion_chunk_characters` and
    `ingestion_chunk_overlap_characters` and is `ingestion.chunking.largest_chunk_characters`.

    Every external passage reaches the corpus through `chunk_text` (`materialise` writes
    nothing else), so this is the number that bounds a fetched page's contribution to a
    model-visible passage — and it is a floor under any bound computed from the corpus
    settings: raise `ingestion_chunk_characters` and the corpus bound climbs, but a fetched
    page is still cut by these constants.
    """
    return CHUNK_TARGET_CHARACTERS + 2 + MINIMUM_CHUNK_CHARACTERS - 1


def extract(response: RawResponse) -> ExtractedDocument | None:
    """§21.4's pipeline, in §21.4's order. The only route from bytes to text.

    Returns `None` where the page was reached and yielded nothing usable — `empty` in
    §10.11's vocabulary, and a genuinely different fact from the block that raises. That
    covers a status that is not a page (`disposition`), a body that is not markup, and a
    page that extracts to less than `MINIMUM_DOCUMENT_CHARACTERS`. Raises
    `BlockedContentError` where the gate fired, because a block says nothing about whether
    the material exists and must never be reported as absence (§32.44), and
    `UnreadablePageError` where the page was refused as too large to read, for the same reason.

    The order inside the gate is cheapest first and body last: the status and vendor headers
    (`antibot.structural`), then what the response *is* (`disposition`), and only then the two
    tiers that read the body — because running a regular expression over a megabyte of
    compressed stream to learn that it is not a page is the cost the order exists to avoid.

    **CPU-bound, so it is never run on an event loop.** It parses a document that can be
    megabytes of markup: measured over 284 real pages, a median 55 ms but a 95th percentile
    near 900 ms. The fetch ladder reads every page it returns in a child process under a
    deadline (`FetchLadder._read`, `reader.MarkupReader`), whichever rung produced it, so a
    page from the ladder arrives judged and this returns at once. A response that arrives
    unjudged is not a page (`disposition`), and reading it goes no further than the gate, which
    is linear in the markup; a caller on a loop still runs it in a thread.
    """
    judgement = assess(response)
    if judgement.blocked is not None:
        raise BlockedContentError(response.url, judgement.blocked)
    if judgement.refused is not None:
        raise UnreadablePageError(response.url, judgement.refused)
    return judgement.document


def assess(response: RawResponse) -> Judgement:
    """`extract`, as a value: the document, the block, or nothing (see `Judgement`)."""
    if response.judgement is not None:
        return response.judgement
    try:
        return Judgement(document=_run(response))
    except BlockedContentError as error:
        return Judgement(blocked=error.verdict)
    except sanitize.UnreadableMarkupError as error:
        logger.warning(
            "A fetched page was refused as too large to read",
            extra={"fetch_rung": response.rung, "fetch_refusal": str(error)},
        )
        return Judgement(refused=str(error))


def _run(response: RawResponse) -> ExtractedDocument | None:
    structural = antibot.structural(response.status, response.headers)
    if structural.blocked:
        _blocked(response, structural)
    if response.parsed is not None:
        return _from_parsed(response)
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

    text, pass_name = _extract_text(sanitised, response.url)
    if len(text) < MINIMUM_DOCUMENT_CHARACTERS:
        return None
    if pass_name != PRECISION_PASS:
        logger.info(
            "The precision pass found no document; the recall pass did",
            extra={"fetch_rung": response.rung, "extraction_pass": pass_name},
        )

    return ExtractedDocument(
        url=response.url,
        title=_title(sanitised, response.url),
        text=text,
        chunks=chunk_text(text),
        rung=response.rung,
        change_status=response.change_status,
    )


PRECISION_PASS: Final = "precision"
RECALL_PASS: Final = "recall"

_EXTRACTION_PASSES: Final[tuple[tuple[str, bool], ...]] = (
    # Precision over recall: a missing paragraph costs an answer some depth, while a
    # retained navigation rail is text the model may quote as though it were a source.
    (PRECISION_PASS, True),
    # The same extractor reading for recall, run only when the pass above found nothing:
    # at that point the choice is between a navigation line and no document at all, and a
    # page a person can read is worth the line (module docstring).
    (RECALL_PASS, False),
)


def _extract_text(sanitised: str, url: str) -> tuple[str, str]:
    """The page's text and which pass produced it. The first pass to reach
    `MINIMUM_DOCUMENT_CHARACTERS` wins; where none does, the last pass's text is returned and
    the caller reports `empty`.

    `trafilatura` deletes every format character, including the ones Arabic and Persian are
    written with (`sanitize.py`); they cross it as tokens and come back afterwards.
    """
    protected, key = sanitize.protect_orthography(sanitised)
    text = ""
    pass_name = PRECISION_PASS
    for name, precision in _EXTRACTION_PASSES:
        pass_name = name
        extracted = trafilatura.extract(
            protected,
            url=url,
            # Comments are other people's text on someone else's page — the least
            # attributable material on the web, and §21.3 already treats the page itself as
            # untrusted.
            include_comments=False,
            # Tables carry the numbers a science or economics answer is actually about, and
            # dropping them would silently make Eulen worse at exactly the questions where a
            # citation matters most.
            include_tables=True,
            include_images=False,
            include_links=False,
            output_format="txt",
            favor_precision=precision,
            favor_recall=not precision,
        )
        text = sanitize.strip_invisible_characters(
            sanitize.restore_orthography(extracted or "", key)
        ).strip()
        if len(text) >= MINIMUM_DOCUMENT_CHARACTERS:
            break
    return text, pass_name


def _from_parsed(response: RawResponse) -> ExtractedDocument | None:
    """A document a local reader already took out of a non-markup body.

    Skips the stages whose input is markup — the block gate's text-to-markup ratio, the
    sanitiser's hidden elements, the extractor — and keeps the one that is about characters:
    a PDF's text layer can carry zero-width and bidirectional-control characters exactly as a
    page can (§21.4). It is untrusted text and is fenced downstream like any other.
    """
    parsed = response.parsed
    assert parsed is not None
    text = sanitize.strip_invisible_characters(parsed.text).strip()
    if len(text) < MINIMUM_DOCUMENT_CHARACTERS:
        return None
    title = sanitize.strip_invisible_characters(parsed.title or "").strip()
    return ExtractedDocument(
        url=response.url,
        title=_bounded_title(title) if title else response.url,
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

    **Read by the title rules alone, not by the whole metadata extractor** (measured
    2026-10-16). `trafilatura.extract_metadata` answered in 253 ms on a 370 KB page and the
    title was the only field anything read; 77% of that was `htmldate` probing the document
    for a publication date. What the extractor does for a *title* is two cheap things in
    order — the head's meta tags, then `extract_title`'s reading of the `<h1>`/`<title>`
    cascade — and calling those directly answers in 0.06 ms on the same page. **The order is
    trafilatura's own**, so this is its precedence and not a second implementation of it: the
    pair is the same code `extract_metadata` calls, reachable because the sanitised markup is
    already a tree here. A test asserts the two agree, so a change to either library is
    caught rather than absorbed. The extractor's later step, cutting a site's own name off the
    end (2.4), is not taken: a source keeps the title its page gave it.
    """
    protected, key = sanitize.protect_orthography(html)
    try:
        tree = document_fromstring(protected)
    except Exception:
        tree = None
    candidate: str | None = None
    if tree is not None:
        try:
            meta, _ = examine_meta(tree)
            candidate = meta.title or extract_title(tree) or None
        except Exception:
            candidate = None
    if candidate is not None:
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


__all__ = [
    "CHUNK_OVERLAP_CHARACTERS",
    "CHUNK_TARGET_CHARACTERS",
    "MARKUP_CONTENT_TYPES",
    "MAXIMUM_TITLE_CHARACTERS",
    "MINIMUM_CHUNK_CHARACTERS",
    "MINIMUM_DOCUMENT_CHARACTERS",
    "PDF_CONTENT_TYPES",
    "PRECISION_PASS",
    "RECALL_PASS",
    "BlockedContentError",
    "Disposition",
    "ExtractedDocument",
    "Judgement",
    "ParsedText",
    "RawResponse",
    "UnreadablePageError",
    "assess",
    "chunk_text",
    "disposition",
    "extract",
    "header_value",
    "largest_chunk_characters",
    "media_type",
]
