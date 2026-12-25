"""Citation enforcement — the guarantee, in code (§10.12, §32.38, §25.3).

## Model Experience

**Model-visible text:** `corrective()`: `CORRECTIVE_INSTRUCTION` followed by one line per failed
citation, a repeated one once, appended as one trailing user message on the single regeneration a
verification failure triggers. Nothing else in this module reaches the model — the citation
*format* is authored in `passages.py`, which is where the passages it refers to are.

**Token effect:** about 110 tokens, plus about 15 and the quotation for each failed citation it
names; a quotation not in its passage adds about 8 and the passage's closest words, or about 23
where the passage holds nothing close (2026-10-22). It is sent on the fraction of grounded turns
whose first answer failed verification, plus the whole regenerated answer beside it. That
regeneration is
**platform cost, not the student's** (§18.9 Group B): it is Eulen's own error rather than
the student's request, and it is recorded against no bucket.

**KV cache effect:** none. The instruction is appended after the failed answer, so the
system prompt, region B and the whole conversation in front of it are read from cache
(§9.4, §32.32) — a regeneration re-pays for its own output and for nothing else.

---

**This is where `EULEN_UX_BLUEPRINT.md` §6.2's promise stops being a prompt and becomes a
guarantee.** A prompt cannot guarantee a citation; a substring check can. Every quoted span
in a generated answer is checked before the answer is finalised:

1. The quote must be a **literal substring** of the chunk it cites.
2. The **cited page** must fall within that chunk's recorded source span.
3. A violation is caught **before the student ever sees it** — the offending citation is
   stripped and the turn is regenerated once with a corrective trailing instruction; a
   second violation degrades to an explicitly uncited answer rather than shipping a
   fabricated citation.
4. **A passage's number after a quotation that the grammar cannot read is a violation, not
   prose.** `[1, ch. 3]`, `[1, 2]`, a malformed run: each is corrected once like any other
   failure, and the terminal degradation strips it. `Verification.passed` therefore cannot be
   true merely because the answer was not understood — the failure mode that looks like
   success. Page ranges (`pp. 14–15`) and runs (`[2]–[5]`) are read and checked, each source of
   a run on its own; anything else fails closed.
5. **A bracket that names no passage is the answer's own.** An interval `[0, 1]`, a year,
   `[2 marks]`, whatever stands in code or a formula: none is checked and none is removed.

**The consequence for streaming, stated plainly because it is a real cost.** §7.5 streams
every turn, and §10.12 requires that a fabricated citation never reach a student. Those two
cannot both hold while a grounded answer is released token by token: a regeneration
replaces an answer that has already been read. So a **grounded** turn buffers its content
until verification has run, and an ungrounded turn streams exactly as it did before. The
student on a grounded turn waits for the answer rather than watching it appear; what they
get in exchange is that every citation in it is true.

**Verification runs against the corpus, not against the passages that were assembled.**
`corpus.chunk_texts` reads the chunk back, because a citation asserts something about a
document — the student can click through to page 14 — and checking against the string that
was put in front of the model would only prove the model copied it.

**A failed span is recorded, not discarded** (§25.3). `message_citations.verified` is
`False` for it, because the monitored metric is the *failure rate* and a table holding only
successes would report zero forever.

**`str.__contains__` plus metadata the parse stage already produced** — §10.12's own
statement of the runtime cost, and it is accurate. The normalisation in
`eulen/knowledge/text.py` is the narrowest one that keeps this a real check rather than a
fuzzy match; widening it would be widening the guarantee.
"""

from __future__ import annotations

import bisect
import difflib
import heapq
import itertools
import logging
import re
import unicodedata
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

from eulen.knowledge import text as text_tools
from eulen.knowledge.passages import MAX_TITLE_CHARACTERS, Passage

logger = logging.getLogger(__name__)

CORRECTIVE_INSTRUCTION: Final = (
    "Some citations in that answer did not check out; each is listed below with the reason. "
    "Write the answer again. Quote only words that appear exactly in the passage you cite "
    "(the line above a passage, naming its kind of source and its title, is not part of "
    "it), cite only the numbers listed in the retrieved material, and give a page only "
    "where that passage shows one. If a claim has no passage that supports it word for "
    "word, make the claim without a citation rather than attaching one that does not fit."
)
"""§10.12's "corrective trailing instruction", as the one retry Eulen pays for. `corrective`
appends the failed citations to it.

The last sentence is the one that changes behaviour. A model told only "your citations were
wrong" reliably produces the same answer with the citations moved, because it has no
sanctioned way to state a claim it cannot source — so the instruction gives it one, which
is also the honest outcome: an uncited sentence is better than a fabricated attribution,
and §6.2 already requires Eulen to say when it is reasoning from general knowledge.

**It names what failed, not only that something did** (2026-10-22). The 13 gold answers the
2026-10-21 generation released uncited were replayed twice with every verification recorded, 25
turns in all:
- 18 passed on the first attempt;
- 5 were corrected by the retry;
- 2 were released uncited again, and in both the retry repeated the quotation that had failed.
  One was "peer-reviewed or preprint literature", the academic rung's own label, quoted as
  passage 2. The other was a sentence no retrieved passage contains.

Of the 13 quotations that failed, 11 appear in no passage the model was shown, and 2 are that
label. A model told which quotation failed, and why, can drop it or quote the passage instead.

Appended as a trailing user message after the failed answer, never prepended (§32.32).
"""

QUOTE_IN_CORRECTION: Final = 300
"""The most of one failed quotation the corrective message repeats, in characters. The
quotation is the model's own text, so it carries no student material it did not already have,
but an answer can quote a whole paragraph, and the retry should not re-pay for it in full."""

QUOTATION_MARKS: Final[tuple[tuple[str, str], ...]] = (
    ('"', '"'),
    ("“", "”"),
    ("«", "»"),
)
"""The quotation marks a citation's span may be wrapped in.

Three pairs because §22.1 makes Arabic an equal language and a model writing Arabic reaches
for guillemets as naturally as an English one reaches for straight quotes — and curly
quotes arrive from any model that has read enough typeset prose. A parser that recognised
only `"` would read a correctly-cited Arabic answer as having no citations at all, which is
the failure mode that looks like success: nothing to verify, so nothing fails.
"""

_STRAIGHT: Final = r'"(?=[^\w\s"]*\w)'
"""A straight mark that opens a quotation. The same character closes one, and only an opening one
has words straight after it."""

_MARK_PATTERN: Final = "|".join(
    (
        rf'(?:{_STRAIGHT}|(?<!\S)"(?= \w))'
        rf'(?P<q0>[^"]+(?:(?<=[\s(\[]){_STRAIGHT}[^"]+"[^"]*){{0,8}})"',
        *(
            f"{opening}(?P<q{index}>[^{opening}{closing}]+){closing}"
            for index, (opening, closing) in enumerate(QUOTATION_MARKS[1:], start=1)
        ),
        '“(?P<q3>[^“”"]+)"',
    )
)
"""One quotation, its words in a `q` group. A straight one may hold others, a few, and is read
whole: `"all cells are "immortal"."` read from its last pair of marks is a quotation of a full stop,
which every passage holds. A space behind the opening mark and a curly quotation closed with a
straight mark are read too, because models write both."""

_PAGE_PREFIXES: Final = r"(?:p\.?|pp\.?|pages?|ص|صفحة)"
_PAGE_NUMBER: Final = r"\d{1,6}"
_PAGE_SPAN: Final = (
    rf"(?P<page>{_PAGE_NUMBER})"
    rf"(?:\s*(?:[-–—]|to|through)\s*(?P<page_end>{_PAGE_NUMBER}))?"
)

_GAP: Final = r"[^\S\r\n]*"
_COMMA: Final = r"[,،;؛]"
_DASH: Final = r"[-–—]"
_REST: Final = r"[^\]\n]{0,200}\]"
"""What closes a bracket that says more than its number."""

_NUMBER: Final = r"(?![0٠])\d{1,3}(?!\d)"
"""A passage's number, counted from 1: never the 0 an interval starts at, and never a year."""

_SOURCE: Final = rf"\[\s*(?P<index>{_NUMBER})\s*(?:[,،]\s*{_PAGE_PREFIXES}\s*{_PAGE_SPAN}\s*)?\]"
"""`[2]`, `[2, p. 14]`, and `[2, pp. 14–15]`, in either language.

**A page range is one citation, not two.** `pp. 14–15` names a span the chunk's own page must
fall inside (`verify`), which is the honest reading of a quotation that crosses a page break:
the quote is checked against the chunk that holds it, and the page it names must include that
chunk's page. `p. 14` is still the form the instruction asks for; the range is accepted
because models write one and a form the parser cannot read is a form nothing verifies.

The marker is deliberately ASCII in both languages — see `passages.CITATION_INSTRUCTION`
for why — but the *separator* accepts the Arabic comma and the page prefix accepts `ص` and
`صفحة`, because those are what a model writing Arabic produces inside the brackets even
when the digits are Western. Accepting them costs one alternation and prevents a whole
class of Arabic citations parsing as uncited prose.
"""

MAX_SOURCE_RUN: Final = 64
"""The longest `[2]–[5]` run expanded into one citation per number. A run longer than this is
refused as unparseable rather than expanded: it is not a citation of many sources but a
malformed marker, and expanding it would let one answer pay for thousands of checks."""

_RUN: Final = (
    rf"\[\s*(?P<first>{_NUMBER})\s*\]{_GAP}(?:{_DASH}|to|through){_GAP}"
    rf"\[\s*(?P<last>\d{{1,6}})\s*\]"
)
"""`[2]–[5]`, and the same run written `[2] - [5]` or `[2] to [5]`.

**Each source in a run is checked on its own** (`extract` emits one citation per number), so
a quotation that is in the first source and not the fourth fails on the fourth. A run is one
marker, kept or removed whole. IEEE — the style the product ships — writes runs this way
(`skills.py`)."""

_QUOTED: Final = re.compile(
    rf"(?:{_MARK_PATTERN}|\"[^\w\"]*\""
    rf"|(?<=[^\s\d(\[–—])[{''.join(closing for _, closing in QUOTATION_MARKS)}])"
    rf"{_GAP}"
    rf"(?:{_RUN}|{_SOURCE}"
    rf"|\[\s*(?P<claim>\d{{1,3}}(?=[a-c]?\s*\])"
    rf"|{_NUMBER}(?=\s*+(?:[^\w\s.:%/\]]|\.?\s*{_PAGE_PREFIXES}\s*\d|(?:and|و|to|through)\s*\d)))"
    rf"{_REST})",
    re.IGNORECASE,
)
"""A passage's number straight after a quotation, whether or not the grammar above accepts it.

**The number is on the quotation's own line** — `CITATION_INSTRUCTION` puts it "straight after
the closing quotation mark" — so only spaces may stand between them, never a line break. A
reference list is why (§32.112): an entry ending in a quoted title, `[2] "Cell division."`, is
followed by the next entry's `[3]`, and read across the line break that is a quotation of
"Cell division." cited to passage 3 — a check that fails, a regeneration, and in the end an
answer released uncited. A line-leading number is a reference label (`strip_bare`), never a
quotation's marker.

**Such a number is a citation claim.** One this module cannot read, or one whose quotation it
cannot (no words between its marks, or only the closing one), must fail closed (`_cited`), because
the alternative is what the guarantee's own docstring names: nothing parsed, so nothing failed.
What is left out counts or measures something: `[2 marks]`, `[95% CI …]`, `[1.4, 3.2]`, the verse
`[2:255]`, the inches of a `5" [1]`. A quotation with no bracket after it is left out too: a
student's own words quoted back, or a term in scare quotes, is not a claim about a source."""

_MARKER: Final = (
    rf"\[\s*{_NUMBER}\s*+"
    rf"(?:\]|(?:{_COMMA}?\s*{_PAGE_PREFIXES}\s*\d|{_COMMA}\s*(?:§|[^\W\d_]{{2}})){_REST})"
)
_SIDE_BY_SIDE: Final = (
    rf"{_MARKER}(?:{_GAP}(?:(?:{_COMMA}|{_DASH}|to|through){_GAP})?(?:(?:and|و){_GAP})?{_MARKER})*"
)
_ADDRESS: Final = r"\(https?:(?:[^\s()]|\([^\s()]*\))*\)"
"""The address a number links to: `[1](https://example.org/a)`."""

_MARKERS: Final = (
    rf"(?:\({_GAP}{_SIDE_BY_SIDE}{_GAP}\)|\[{_SIDE_BY_SIDE}\]{_ADDRESS}|{_SIDE_BY_SIDE}(?!-?\w|\())"
)
"""Passage numbers wherever they stand, side by side as one, with the parentheses or the link round
them where those hold nothing else: `[2]`, `[2, p. 14]`, `[1, ch. 3]`, `[2][3]`, `[1] و[2]`,
`([1], [3])`, `[[2]](https://example.org/a)`. A number joined to the word after it, `[6]-gingerol`,
and one that is itself the text of a link, `[2](https://example.org/a)`, are the answer's own."""

_NUMBERS: Final = re.compile(rf"(?<!\b[a-z]){_MARKERS}", re.IGNORECASE)
_NUMBERS_BESIDE_CODE: Final = re.compile(rf"(?<![a-z0-9_\])]){_MARKERS}", re.IGNORECASE)
"""The same in an answer that writes code (`_writes_code`), where a number straight after a Latin
word, a bracket or a parenthesis is an index: `items[2]`, `f(x)[3]`. In any other answer only one
straight after a single letter is, `a[1]`; behind a word it is a passage's number written without
its space."""

_SEVERAL: Final = re.compile(
    rf"\[\s*{_NUMBER}(?:\s*(?:{_COMMA}|{_DASH}|and|و|to|through)\s*{_NUMBER})+\s*\]", re.IGNORECASE
)
"""Several numbers in one bracket: passages, `[1, 3]` and `[2–5]`, or an interval or a list, which
are written the same (`_numbers`)."""

_INTERVAL: Final = re.compile(
    r"(?:\b(?:on|over|between|CI|intervals?|range|domain)|على|فترة|المجال|[=∈×])\W{0,3}\Z",
    re.IGNORECASE,
)
"""What stands before an interval: "continuous on [1, 3]"."""

_FORMULA: Final = r"(?<!\\)\\[(\[]"
_VERBATIM: Final = re.compile(
    r"^[ \t>]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*(?P<fence>`{3,}+(?!.*`)|~{3,})"
    r"[\s\S]*?(?:^[ \t>]*(?P=fence)|\Z)"
    r"|(?<!`)(?P<mark>`++|\$\$)(?:(?!\n[ \t]*\n)[\s\S])+?(?<!`)(?P=mark)(?!`)"
    rf"|{_FORMULA}(?:(?!\n[ \t]*\n|{_FORMULA})[\s\S])+?\\[)\]]",
    re.MULTILINE,
)
"""Code and formulas, as the page and the export read them: a fence to its end, or to the answer's
where it is never closed, and inline code or a formula within its paragraph."""


def _prose(answer: str) -> str:
    """`answer` with its code and formulas blanked out, and all else where it stood."""
    return _VERBATIM.sub(lambda match: "_" * len(match[0]), answer)


def _writes_code(answer: str) -> bool:
    """Whether `answer` holds code. A formula is not code, and neither is a diagram."""
    return any(
        "mermaid" not in match[0].partition("\n")[0]
        for match in _VERBATIM.finditer(answer)
        if match["fence"] or (match["mark"] or "").startswith("`")
    )


class Verdict(StrEnum):
    """Why one span passed or failed. Recorded so a failure rate is diagnosable."""

    VERIFIED = "verified"
    """Both checks passed."""

    UNKNOWN_PASSAGE = "unknown_passage"
    """The answer cited a number that was not in the retrieved material — an invented
    reference, which is the failure a substring check alone would never catch because
    there is nothing to check it against."""

    QUOTE_NOT_FOUND = "quote_not_found"
    """§10.12 check 1: the quoted words are not literally in the chunk. A paraphrase
    presented as a quotation lands here, and so does a fabrication."""

    PAGE_MISMATCH = "page_mismatch"
    """§10.12 check 2: the cited page is not the one the chunk came from. The quote may be
    real and the attribution is still wrong — a student following it lands on the wrong
    page and finds nothing."""

    UNPARSEABLE_MARKER = "unparseable_marker"
    """A passage's number after a quotation that this module cannot read — `[1, ch. 3]`,
    `[1, p. 14, 15]`, a run backwards or longer than `MAX_SOURCE_RUN`. It is a violation
    rather than prose, so the answer is corrected once and then released uncited: a citation
    nothing can parse must never pass as an answer with nothing to check."""


@dataclass(frozen=True, slots=True)
class Citation:
    """One quoted span, as the answer stated it and as verification found it."""

    quote: str
    index: int
    """The one-based passage number the answer cited, as written."""

    page: int | None
    """The page the answer cited, or `None` where it cited none."""

    span: tuple[int, int]
    """Where the citation stands in the answer, from its quotation to the end of its marker. The
    citations of one run share it."""

    verdict: Verdict = Verdict.VERIFIED
    chunk_id: uuid.UUID | None = None
    char_start: int = -1
    char_end: int = -1
    """Where the quote sits inside the chunk's text in the form the check compares
    (`text.comparable`), or `(-1, -1)` where it does not.

    The sentinel rather than zero, for the reason `message_citations` records: a failed
    citation has no position in the chunk, and a fabricated zero would read as the first
    character of it.
    """

    page_end: int | None = None
    """The last page of a cited range (`pp. 14–15`), or `None` for one page or none.

    Kept on a failure so the corrective message can restate what the answer claimed; a
    verified citation records the chunk's own page in `page`, which is where the quotation
    actually is."""

    @property
    def verified(self) -> bool:
        return self.verdict is Verdict.VERIFIED


@dataclass(frozen=True, slots=True)
class Verification:
    """One answer's citations, checked (§10.12)."""

    citations: tuple[Citation, ...] = ()

    @property
    def violations(self) -> tuple[Citation, ...]:
        return tuple(citation for citation in self.citations if not citation.verified)

    @property
    def passed(self) -> bool:
        """Whether every span in this answer checked out.

        An answer with no citations passes. That is not a loophole: a turn that grounded
        nothing has nothing to fabricate, and §10.12's degraded outcome — an explicitly
        uncited answer — is *defined* as the acceptable end state, so treating "no
        citations" as a failure would make the fallback unreachable.

        **"No citations" means no passage's number after a quotation either.** One the
        grammar cannot read is a citation claim (`_QUOTED`), so it is a violation and this
        cannot be true while one is present.
        """
        return not self.violations


def _cited(answer: str) -> list[Citation]:
    """Every quotation with a passage's number after it, in the order the answer makes them.

    A run (`[2]–[5]`) is one citation per number. A citation that cannot be read is among them,
    already `UNPARSEABLE_MARKER`; one inside code or a formula is not a citation.
    """
    found: list[Citation] = []
    for match in _QUOTED.finditer(_prose(answer)):
        start, end = max(match.span(name) for name in match.groupdict() if name[0] == "q")
        quote = answer[start:end]
        first = int(match["index"] or match["first"] or match["claim"])
        last = int(match["last"] or first)
        read = quote and not match["claim"] and first <= last <= first + MAX_SOURCE_RUN
        page, page_end = match["page"], match["page_end"]
        found += [
            Citation(
                quote=quote,
                index=index,
                page=int(page) if page else None,
                page_end=int(page_end) if page_end else None,
                span=match.span(),
                verdict=Verdict.VERIFIED if read else Verdict.UNPARSEABLE_MARKER,
            )
            for index in range(first, (last if read else first) + 1)
        ]
    return found


def extract(answer: str) -> tuple[Citation, ...]:
    """Every citation in an answer that can be read, in the order the answer makes them."""
    return tuple(
        citation
        for citation in _cited(answer)
        if citation.verdict is not Verdict.UNPARSEABLE_MARKER
    )


def verify(
    answer: str,
    passages: Sequence[Passage],
    chunks: Mapping[uuid.UUID, tuple[str, int | None]],
) -> Verification:
    """Run §10.12's two checks over every span in `answer`.

    `passages` maps the numbers the model cited onto chunks; `chunks` is those chunks read
    back from the corpus. Both are needed and neither substitutes for the other: the first
    is what "passage 2" *meant* on this turn, and the second is what the document actually
    says.

    A chunk missing from `chunks` — deleted between assembly and verification, or never
    fetched — fails as `quote_not_found` rather than passing. An unverifiable citation is
    not a verified one, and defaulting the other way would make a race condition into a
    silent hole in the guarantee.
    """
    checked: list[Citation] = []
    for citation in _cited(answer):
        if citation.verdict is Verdict.UNPARSEABLE_MARKER:
            checked.append(citation)
            continue
        if not 1 <= citation.index <= len(passages):
            checked.append(_failed(citation, Verdict.UNKNOWN_PASSAGE))
            continue
        passage = passages[citation.index - 1]
        body, page = chunks.get(passage.chunk_id, (None, None))
        if body is None:
            checked.append(_failed(citation, Verdict.QUOTE_NOT_FOUND, passage.chunk_id))
            continue
        offset = text_tools.contains(body, citation.quote)
        if offset < 0:
            checked.append(_failed(citation, Verdict.QUOTE_NOT_FOUND, passage.chunk_id))
            continue
        if citation.page is not None:
            last_page = citation.page_end if citation.page_end is not None else citation.page
            if page is None or not citation.page <= page <= last_page:
                checked.append(_failed(citation, Verdict.PAGE_MISMATCH, passage.chunk_id))
                continue
        checked.append(
            Citation(
                quote=citation.quote,
                index=citation.index,
                # The page the quotation is actually on, which for a range is the chunk's
                # own page rather than the first page the answer named.
                page=page if citation.page is not None else None,
                span=citation.span,
                verdict=Verdict.VERIFIED,
                chunk_id=passage.chunk_id,
                char_start=offset,
                char_end=offset + len(text_tools.comparable(citation.quote)),
            )
        )
    return Verification(citations=tuple(checked))


def _failed(citation: Citation, verdict: Verdict, chunk_id: uuid.UUID | None = None) -> Citation:
    return Citation(
        quote=citation.quote,
        index=citation.index,
        page=citation.page,
        page_end=citation.page_end,
        span=citation.span,
        verdict=verdict,
        chunk_id=chunk_id,
    )


def _marker(answer: str, citation: Citation) -> tuple[int, int]:
    """The brackets of `citation`, without the quotation in front of them."""
    start, end = citation.span
    return answer.index("[", start + len(citation.quote) + 1), end


def _numbers(
    answer: str, passages: Sequence[Passage], kept: Sequence[tuple[int, int]] = ()
) -> Iterator[tuple[int, int]]:
    """Where the passage numbers of `answer` stand, less what `kept` covers of them.

    Several in one bracket are passage numbers where each is one of `passages`, in their order,
    and the words before them do not introduce an interval. Every such bracket of the 1,712
    recorded answers was one, 59 in all, and each interval stood in a formula (2026-12-24).
    """
    prose, spans = _prose(answer), sorted(kept)
    pattern = _NUMBERS_BESIDE_CODE if _writes_code(answer) else _NUMBERS

    def as_one(match: re.Match[str]) -> str:
        numbers = [int(number) for number in re.findall(r"\d+", match[0])]
        before = prose[max(0, match.start() - 20) : match.start()]
        ordered = numbers == sorted(set(numbers)) and numbers[-1] <= len(passages)
        if not ordered or _INTERVAL.search(before):
            return match[0]
        return "[1".ljust(len(match[0]) - 1) + "]"

    for match in pattern.finditer(_SEVERAL.sub(as_one, prose)):
        start, end = match.span()
        before = bisect.bisect_left(spans, (end, 0))
        start = max(start, spans[before - 1][1]) if before else start
        if start < end:
            yield start, end


def _without(answer: str, spans: Iterable[tuple[int, int]]) -> str:
    """`answer` less `spans`, which may overlap, and the spaces in front of each."""
    left, cursor = "", 0
    for start, end in sorted(spans):
        left += answer[cursor:start].rstrip(" \t\u00a0")
        cursor = max(cursor, end)
    return left + answer[cursor:]


def strip_all(answer: str, passages: Sequence[Passage] = ()) -> str:
    """Remove every passage number — §10.12's second-violation degradation.

    "A second violation degrades to an explicitly uncited answer rather than shipping a
    fabricated citation." This is the mechanical half of that; the honest half is that no
    `message_citations` row survives as verified, so nothing downstream renders a source
    for a claim that has none.

    **The quotation stays and the attribution goes**, whether or not either could be read: the
    model may well have written something true and attributed it wrongly, and deleting the claim
    would be Eulen editing an answer rather than correcting a reference. `passages` is the
    material the answer was written from.
    """
    quoted = [_marker(answer, citation) for citation in _cited(answer)]
    linked = re.compile(_ADDRESS)
    addresses = (match.span() for _, end in quoted if (match := linked.match(answer, end)))
    return _without(answer, [*quoted, *addresses, *_numbers(answer, passages)])


REFERENCE_LABEL: Final = re.compile(
    r"^[^\S\r\n]*(?:(?:[-*+]|\d+[.)])[^\S\r\n]+)?"
    r"(?P<label>\[[ \t]*(?P<index>\d{1,3})[ \t]*\])[^\S\r\n]+(?P<entry>\S[^\r\n]*)",
    re.MULTILINE,
)
"""A number that starts a line and has an entry after it: `[1] J. A. Smith, "Title," 2020.`

**A list marker may stand in front of it**, at any indentation: `- [1] …`, `* [1] …`, `+ [1] …`,
`1. [1] …`, `1) [1] …`. A reference list is a list, and a model writes it as one as often as
not — the IEEE instruction's own examples are bullets — so a label behind a marker starts its
entry exactly as one at the margin does. Nothing else may: a number further into the line is a
bare marker."""


def _reference_labels(answer: str, passages: Sequence[Passage]) -> list[tuple[int, int]]:
    """The reference-list labels `answer` keeps: each a number a verified quotation carries, at
    the start of a line that names that passage's title (founder decision 2026-11-13, §32.112).

    **A label is a reference, not an attribution, and only these three facts make it one.** A
    numbered reference list (IEEE) starts each entry with its source's number, and a student who
    asked for one in a grounded answer received a list whose numbers had all been removed. So:

    - **The number must already be proved.** It is the number of a quotation this answer keeps
      (`extract`), which by the time this runs has verified — so a label never names a passage the
      answer has not quoted, nor one the retrieved material does not hold.
    - **It starts its line**, or its list item (`REFERENCE_LABEL`). A number in a sentence is the
      bare marker the 2026-10-23 rule removes, whatever it names (`_QUOTED` keeps a line-leading
      number from being read as a quotation's marker).
    - **The rest of the line names that passage's title** — the title the passage block showed the
      model (`passages.MAX_TITLE_CHARACTERS`), compared as §10.12 compares text but ignoring case,
      because a style's capitalisation rules recase titles. A line that names some other source,
      or none, is not this passage's entry: a paragraph that opens with "[1]" keeps no number.

    Nothing else is checked, and nothing else need be: the entry's other details are the style's
    and the student's (`services.skills._SOURCE_RULES` forbids inventing them), and a label that
    fails any of the three goes like any bare marker, leaving the entry's words where they are.
    """
    quoted = {citation.index for citation in extract(answer)}
    kept: list[tuple[int, int]] = []
    for match in REFERENCE_LABEL.finditer(answer):
        index = int(match.group("index"))
        if index not in quoted or not 1 <= index <= len(passages):
            continue
        title = passages[index - 1].document_title.strip()[:MAX_TITLE_CHARACTERS]
        named = text_tools.comparable(title).casefold()
        if named and named in text_tools.comparable(match.group("entry")).casefold():
            kept.append(match.span("label"))
    return kept


def strip_bare(answer: str, passages: Sequence[Passage] = ()) -> str:
    """Remove the citation numbers no quotation carries, keeping every word (§10.12).

    **A bare number is an attribution nothing can check.** §10.12 verifies a quotation against
    the passage its number names; a number after a paraphrase or a summary names a passage
    without saying what in it supports the claim. `EULEN_UX_BLUEPRINT.md` §6.2 promises "not a
    bare citation number, a genuinely checkable reference". The 2026-10-22 gold answers carried
    927 bare markers in 177 of 211 answers, against 385 quoted citations, every one verified.
    `CITATION_INSTRUCTION` now asks for none (founder decision, 2026-10-23); this is what makes
    that true of what a student receives.

    A quoted citation (`extract`) keeps its marker, and a number in its quotation is the
    source's own. A reference-list label that `_reference_labels` proves against `passages`, the
    material the answer was verified against, stays too. Called on an answer whose every
    quotation verified; any other is released uncited (`strip_all`). What joins a removed
    number to the one before it goes with it, and so do the spaces in front; a line break stays.
    """
    kept = [citation.span for citation in extract(answer)]
    kept += _reference_labels(answer, passages)
    return _without(answer, _numbers(answer, passages, kept))


@dataclass(frozen=True, slots=True)
class Marker:
    """One citation marker as it stands in an answer: its bracket, and what it cites."""

    start: int
    end: int
    """The bracket text alone, `[2, p. 14]` or the whole run `[2]–[5]`, as a half-open range of
    code points into the answer. The quotation in front of it is not part of it."""

    citations: tuple[Citation, ...]
    """What `extract` read from this marker: one citation, or one per number of a run, in the
    run's own order."""


def markers(answer: str) -> tuple[Marker, ...]:
    """Every citation marker in `answer`, in order, each with the citations it carries.

    One `extract` pass, grouped by the span a run's citations share. So the citations of the
    markers, taken in order, are `extract(answer)` exactly, which is the order the writers
    number their rows in (`MessageCitation.ordinal`).
    """
    found: list[Marker] = []
    for _, grouped in itertools.groupby(extract(answer), key=lambda citation: citation.span):
        cited = tuple(grouped)
        start, end = _marker(answer, cited[0])
        found.append(Marker(start=start, end=end, citations=cited))
    return tuple(found)


def withdrawn(citations: Sequence[Citation]) -> tuple[Citation, ...]:
    """What an answer released uncited (`strip_all`) keeps of its citations: the failures.

    They are recorded so §25.3's failure rate sees them. A span that verified is not kept:
    its marker is gone from the answer, so a `verified` row would show the student a source
    for a claim the answer no longer attributes — the thread's cited passages, the page jump
    and the export all read `verified` rows. Kept as unverified instead, it would count a
    span that passed as one that failed.
    """
    return tuple(citation for citation in citations if not citation.verified)


CLOSEST_FLOOR: Final = 0.6
"""How alike a passage's words must read to a failed quotation before the correction offers
them (`closest`, `difflib`'s ratio). Below it the quotation is not a near miss but words the
passage does not hold, and offering the passage's nearest words would invite the model to
attach the quotation to text that says something else."""

CLOSEST_STARTS: Final = 8
"""How many places of a passage `closest` scores: those that share the most letters in a row with
the quotation. Scoring every place held the event loop for up to 33 seconds a quotation; of 16,063
altered quotations from recorded answers, these eight missed closer words for 57 (2026-12-25)."""


def _pieces(text: str) -> list[str]:
    """Every three letters in a row of `text`, the space at either end among them, read without
    their marks: an Arabic passage is often printed with its vowels and quoted without them."""
    letters = "".join(
        letter
        for letter in unicodedata.normalize("NFD", f" {text} ")
        if not unicodedata.combining(letter)
    )
    return [letters[at : at + 3] for at in range(len(letters) - 2)]


def closest(passage: str, quote: str) -> str | None:
    """The run of `passage`'s words that reads most like `quote`, or `None` where none is close.

    **A help to the retry, never to the check.** A near miss is the commonest failed quotation:
    a name with one letter changed ("البغبغاء" for "الببغاء"), an Arabic word in another
    spelling ("دلاله احصائيه" for "دلالة إحصائية"), emphasis written into the quotation
    ("*C. trachomatis*"). Told only that the words are not in the passage, the model repeated
    them. Shown the words the passage does hold, it can copy them. Verification still asks for
    a literal substring (`verify`). This only shows the model the substring it nearly wrote.

    Windows of the passage's words around the quotation's length, from the `CLOSEST_STARTS` most
    promising places, are scored by `difflib`'s ratio, with its cheap upper bounds tried first. It
    runs only on the retry path, over one passage per failed quotation, and `corrective` is called
    in a worker thread: a few milliseconds each, but an answer can fail many.
    """
    words = text_tools.comparable(passage).split(" ")
    target = text_tools.comparable(quote)
    if not target or words == [""]:
        return None
    length = len(target.split(" "))
    asked = set(_pieces(target))
    shared = [
        0,
        *itertools.accumulate(sum(piece in asked for piece in _pieces(word)) for word in words),
    ]
    starts = heapq.nlargest(
        CLOSEST_STARTS,
        range(len(words)),
        key=lambda start: shared[min(start + length, len(words))] - shared[start],
    )
    best, best_ratio = None, CLOSEST_FLOOR
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(target)
    for start in starts:
        for size in range(max(1, length - 2), length + 3):
            candidate = " ".join(words[start : start + size])
            matcher.set_seq1(candidate)
            if matcher.real_quick_ratio() < best_ratio or matcher.quick_ratio() < best_ratio:
                continue
            ratio = matcher.ratio()
            if ratio > best_ratio:
                best, best_ratio = candidate, ratio
    return best


def corrective(violations: Sequence[Citation], passages: Sequence[Passage] = ()) -> str:
    """`CORRECTIVE_INSTRUCTION`, followed by each failed citation and why it failed.

    One line per violation, in the order the answer made them, a repeated one once: the
    quotation as the answer wrote it (cut at `QUOTE_IN_CORRECTION`), its citation, and the reason
    in the words the model can act on: the words are not in that passage, there is no such
    passage, or the passage is not from that page. `passages` are the numbered passages the
    citations refer to. Where a quotation was not in its passage and the passage holds words
    close to the part shown (`closest`), the line also gives those words. Where it holds nothing
    close, the model is quoting the source from memory: told only that the words were missing, it
    repeated them (en-067 in the 2026-10-22 replay), so the line tells it to state the claim
    unquoted and uncited, or drop it, as `CORRECTIVE_INSTRUCTION`'s last sentence does for every
    claim.
    """
    lines: list[str] = []
    for citation in dict.fromkeys(replace(violation, span=(0, 0)) for violation in violations):
        quote = _cut(citation.quote)
        if citation.page is None:
            page = ""
        elif citation.page_end is None:
            page = f", p. {citation.page}"
        else:
            page = f", pp. {citation.page}–{citation.page_end}"
        if citation.verdict is Verdict.UNPARSEABLE_MARKER:
            reason = (
                "this citation cannot be read; write it as [n] or [n, p. 14], or as "
                "[n, pp. 14–15] for a range and [n]–[m] for several sources"
            )
        elif citation.verdict is Verdict.UNKNOWN_PASSAGE:
            reason = f"there is no passage {citation.index}"
        elif citation.verdict is Verdict.PAGE_MISMATCH:
            if citation.page_end is None:
                reason = f"passage {citation.index} does not come from page {citation.page}"
            else:
                reason = (
                    f"passage {citation.index} does not come from pages "
                    f"{citation.page}–{citation.page_end}"
                )
        else:
            reason = f"these words are not in passage {citation.index}"
            if 1 <= citation.index <= len(passages):
                near = closest(
                    passages[citation.index - 1].text, citation.quote[:QUOTE_IN_CORRECTION]
                )
                if near is not None:
                    reason += f'; the closest words it holds are "{_cut(near)}"'
                else:
                    reason += (
                        "; nothing in it reads like this, so state it without quotation marks"
                        " and without a citation, or leave it out"
                    )
        lines.append(f'- "{quote}" [{citation.index}{page}]: {reason}.')
    if not lines:
        return CORRECTIVE_INSTRUCTION
    return "\n\n".join((CORRECTIVE_INSTRUCTION, "\n".join(lines)))


def _cut(quote: str) -> str:
    """`quote`, cut at `QUOTE_IN_CORRECTION` characters with an ellipsis where it was longer."""
    if len(quote) > QUOTE_IN_CORRECTION:
        return quote[:QUOTE_IN_CORRECTION].rstrip() + "…"
    return quote


def log_outcome(verification: Verification, *, attempt: int) -> None:
    """One structured line per verification (§25.3).

    Carries counts and verdicts, never the quote: §25.1 redacts at the logging boundary,
    and the quoted span is a student's coursework by the time it reaches here.
    """
    logger.info(
        "Citations verified",
        extra={
            "citation_attempt": attempt,
            "citation_count": len(verification.citations),
            "citation_violations": len(verification.violations),
            "citation_verdicts": [citation.verdict.value for citation in verification.violations],
        },
    )


__all__ = [
    "CLOSEST_FLOOR",
    "CLOSEST_STARTS",
    "CORRECTIVE_INSTRUCTION",
    "QUOTATION_MARKS",
    "QUOTE_IN_CORRECTION",
    "REFERENCE_LABEL",
    "Citation",
    "Marker",
    "Verdict",
    "Verification",
    "closest",
    "corrective",
    "extract",
    "log_outcome",
    "markers",
    "strip_all",
    "strip_bare",
    "verify",
    "withdrawn",
]
