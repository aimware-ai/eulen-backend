"""What a DOI or a web address is: the fields a reference to it is written from (§16.1).

**A DOI is asked of its registrant**, Crossref first and DataCite for what Crossref does not hold,
as `preprint_resolution` asks them. **An address is read for a DOI first**: one in the address
itself, then one the page declares, because the registrant's record is complete where a page's own
tags seldom are. A page with none is described by the tags it carries (the `citation_*` set
publishers write for reference managers, then what its markup says), and is a web page.

**Read through the fetch ladder and never past its free rung** (`NoBilledRungs`): the SSRF guard,
the per-host throttle and the block gate apply, and looking a page up costs nobody anything.

**Nothing is guessed.** A field no source states is absent, for the student to fill in. The answer
is offered to them to check and is never written by this module.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final
from urllib.parse import parse_qsl, unquote, urlsplit

from trafilatura import extract_metadata

from eulen.knowledge.external import sanitize
from eulen.knowledge.external.boundary import Disposition, disposition
from eulen.knowledge.external.credibility import CredibilitySignals, normalise_doi
from eulen.knowledge.external.fetch import FetchError, FetchLadder, NoBilledRungs
from eulen.knowledge.external.guard import SSRFRejectedError, admissible_url
from eulen.knowledge.external.pacing import PacingDecision, ProviderPacer
from eulen.knowledge.external.providers import ProviderError, clean_abstract, int_field, text_field
from eulen.knowledge.external.providers.crossref import NAME as CROSSREF
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.datacite import NAME as DATACITE
from eulen.knowledge.external.providers.datacite import DataCiteProvider
from eulen.knowledge.external.reader import (
    MarkupReader,
    ReaderUnavailableError,
    ReadRefusedError,
)

logger = logging.getLogger(__name__)

REGISTRANT_TIMEOUT_SECONDS: Final = 6.0
"""How long one registrant has to answer. A student is waiting, and may type the reference in."""

PAGE_TIMEOUT_SECONDS: Final = 20.0
"""How long reading a web page may take in all, its redirects included."""

MAX_FIELD_CHARACTERS: Final = 1_000
"""The most of any one field a page may supply: what a page says of itself is as long as its
author likes."""

MAX_NAMES: Final = 100
"""The most authors, or editors, one record is read for."""


class WorkKind(StrEnum):
    ARTICLE = "article"
    BOOK = "book"
    CHAPTER = "chapter"
    CONFERENCE = "conference"
    THESIS = "thesis"
    REPORT = "report"
    DATASET = "dataset"
    WEBPAGE = "webpage"
    MISC = "misc"


@dataclass(frozen=True, slots=True)
class Name:
    """A person's name in its two parts, or a whole name where the source does not split it."""

    given: str = ""
    family: str = ""
    literal: str = ""


@dataclass(frozen=True, slots=True)
class Work:
    title: str
    kind: WorkKind
    authors: tuple[Name, ...] = ()
    editors: tuple[Name, ...] = ()
    year: int | None = None
    published_on: str | None = None
    """The date as far as it is stated: `2024`, `2024-05` or `2024-05-17`."""
    venue: str | None = None
    """What the work appeared in: a journal, the book a chapter is in, a site. A book's, thesis's
    or report's is its publisher."""
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None
    place: str | None = None
    edition: str | None = None
    doi: str | None = None
    url: str | None = None
    abstract: str | None = None


class LookupFailure(StrEnum):
    NOT_RECOGNISED = "not_recognised"
    """Neither a DOI nor a web address Eulen may open."""
    NOT_FOUND = "not_found"
    """A DOI no registrant holds."""
    UNAVAILABLE = "unavailable"
    """A registrant that did not answer, or a page that could not be read."""


class WorkLookupError(RuntimeError):
    def __init__(self, reason: LookupFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True)
class WorkFinder:
    crossref: CrossrefProvider
    datacite: DataCiteProvider
    ladder: FetchLadder
    reader: MarkupReader
    pacer: ProviderPacer

    async def find(self, identifier: str) -> Work:
        """What a DOI or a web address names, or `WorkLookupError` saying why it cannot be told."""
        doi = normalise_doi(identifier)
        if doi is not None:
            return await self._registered(doi)
        address = identifier.strip()
        if "://" not in address:
            address = f"https://{address}"
        try:
            address = admissible_url(address)
        except SSRFRejectedError:
            raise WorkLookupError(LookupFailure.NOT_RECOGNISED) from None
        if (doi := doi_in_address(address)) is not None:
            try:
                return await self._registered(doi)
            except WorkLookupError as error:
                # The address may only look as if it held a DOI; the page can still say.
                logger.info("No record under an address's DOI", extra={"lookup": error.reason})
        return await self._page(address)

    async def _registered(self, doi: str) -> Work:
        """The registrant's record, asking the second only what the first does not hold."""
        unanswered = False
        for vendor, ask, read in (
            (CROSSREF, self.crossref.work, from_crossref),
            (DATACITE, self.datacite.work, from_datacite),
        ):
            try:
                async with self._reserved(vendor) as decision:
                    if not decision.allowed:
                        unanswered = True
                        continue
                    record = await ask(doi, timeout=REGISTRANT_TIMEOUT_SECONDS)
            except ProviderError:
                logger.warning(
                    "A registrant did not answer", exc_info=True, extra={"provider_vendor": vendor}
                )
                unanswered = True
                continue
            work = read(record, doi) if record is not None else None
            if work is not None:
                return work
        raise WorkLookupError(LookupFailure.UNAVAILABLE if unanswered else LookupFailure.NOT_FOUND)

    def _reserved(self, vendor: str) -> AbstractAsyncContextManager[PacingDecision]:
        return self.pacer.reserve(vendor, timeout_seconds=REGISTRANT_TIMEOUT_SECONDS)

    async def _page(self, address: str) -> Work:
        try:
            async with asyncio.timeout(PAGE_TIMEOUT_SECONDS):
                response = await self.ladder.fetch(address, meter=NoBilledRungs())
                judged = response.judgement
                if (
                    disposition(response) is not Disposition.READABLE
                    or judged is None
                    or judged.blocked is not None
                    or judged.refused is not None
                ):
                    raise WorkLookupError(LookupFailure.UNAVAILABLE)
                work = await self.reader.run(from_page, (response.body, response.url))
        except SSRFRejectedError:
            raise WorkLookupError(LookupFailure.NOT_RECOGNISED) from None
        except (FetchError, TimeoutError, ReadRefusedError, ReaderUnavailableError) as error:
            logger.info(
                "A page was not read for a reference", extra={"lookup": type(error).__name__}
            )
            raise WorkLookupError(LookupFailure.UNAVAILABLE) from error
        if work is None:
            raise WorkLookupError(LookupFailure.UNAVAILABLE)
        if work.doi is not None:
            try:
                return await self._registered(work.doi)
            except WorkLookupError as error:
                logger.info("No record under a page's DOI", extra={"lookup": error.reason})
        return work


_ADDRESS_DOI: Final = re.compile(r"/(10\.\d{4,9}/[^?#]+)")
_QUERY_DOI: Final = re.compile(r"(?:^|[/:])(10\.\d{4,9}/.+)")
_QUERY_NAMES: Final = frozenset({"id", "doi"})
"""What a site that names its own page in the query calls it: `…/article?id=10.1371/…` is PLOS's.
Under any other name a DOI there can be another paper's."""

_ADDRESS_SUFFIX: Final = re.compile(
    r"(?:[/.](?:full|pdf|epdf|abstract|html|meta|summary|references|full-text|fulltext)(?:\+html)?"
    r"|/(?:figures|tables)/\d+)+/?$",
    re.IGNORECASE,
)
"""What publishers write after a DOI in an address, which is no part of it."""

_PREPRINT_VERSION: Final = re.compile(r"(?<=\d)v\d+(?:\.[a-z.-]+)?$")
"""What bioRxiv and medRxiv write after a DOI: `10.64898/2026.01.02.123456v2`, and after that the
tab the reader is on, `.supplementary-material`."""

_ARCHIVES: Final = {
    "pmid": re.compile(
        r"https?://(?:pubmed\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed"
        r"|(?:www\.)?europepmc\.org/(?:article|abstract)/MED)/(\d+)",
        re.IGNORECASE,
    ),
    "pmcid": re.compile(
        r"https?://(?:(?:pmc\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pmc"
        r"|(?:www\.)?europepmc\.org(?:/pmc)?)/articles"
        r"|(?:www\.)?europepmc\.org/(?:article|abstract)/PMC)/PMC(\d+)",
        re.IGNORECASE,
    ),
    "arxiv": re.compile(
        r"https?://(?:(?:www|export)\.)?arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z.-]+/\d{7})",
        re.IGNORECASE,
    ),
}
"""The archives whose addresses hold a paper's number, by the scheme it is filed under."""


def doi_in_address(address: str) -> str | None:
    """The DOI in a publisher's address (`…/doi/full/10.1002/abc`), or `None`: also for what cannot
    be read as an address, which an imported reference may hold as its own."""
    try:
        parts = urlsplit(address)
    except ValueError:
        return None
    found = _ADDRESS_DOI.search(unquote(parts.path)) or next(
        (
            named
            for name, value in parse_qsl(parts.query)
            if name.casefold() in _QUERY_NAMES and (named := _QUERY_DOI.search(value)) is not None
        ),
        None,
    )
    return normalise_doi(_ADDRESS_SUFFIX.sub("", found[1])) if found is not None else None


def paper_at(address: str) -> tuple[CredibilitySignals, ...]:
    """The paper an address names, by a DOI or by the number of the archive it is on. Empty where
    it names none.

    **More than one where the DOI can be read in more than one way**, the whole of it first. A
    publisher adds a version or a number of its own (`…/10.1093/brain/awaa001/5736064`), and
    nothing in the address says where the DOI ends. `PapersMet.give` says which one holds.
    """
    if (doi := doi_in_address(address)) is not None:
        parts = doi.split("/")
        shorter = ("/".join(parts[:length]) for length in range(len(parts), 1, -1))
        readings = (each for one in shorter for each in (one, _PREPRINT_VERSION.sub("", one)))
        return tuple(CredibilitySignals(doi=each) for each in dict.fromkeys(readings))
    for scheme, pattern in _ARCHIVES.items():
        if (found := pattern.match(address)) is not None:
            return (CredibilitySignals(external_ids={scheme: found[1]}),)
    return ()


def _line(value: object) -> str | None:
    """A field as one line of plain text: its markup read, invisible characters gone, bounded."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    text = " ".join(sanitize.strip_invisible_characters(clean_abstract(value)).split())
    return text[:MAX_FIELD_CHARACTERS] or None


def _first(value: object) -> str | None:
    return _line(value[0]) if isinstance(value, list) and value else None


def _dated(parts: Iterable[object]) -> str | None:
    """`(2024, 5, 17)` as `2024-05-17`, stopping at the first part that is not stated."""
    written: list[str] = []
    for part, width, highest in zip(parts, (4, 2, 2), (9999, 12, 31), strict=False):
        if not isinstance(part, int) or not 0 < part <= highest:
            break
        written.append(f"{part:0{width}d}")
    return "-".join(written) or None


_ISO_DATE: Final = re.compile(r"(\d{4})(?:[-/](\d{1,2})(?:[-/](\d{1,2}))?)?(?!\d)")


def _date_text(value: object) -> str | None:
    """The date a source writes as text, year first, as far as it states one."""
    found = _ISO_DATE.match(value.strip()) if isinstance(value, str) else None
    return _dated(int(part) for part in found.groups() if part) if found is not None else None


def _year(published_on: str | None) -> int | None:
    return int(published_on[:4]) if published_on else None


_CROSSREF_KINDS: Final[Mapping[str, WorkKind]] = {
    "journal-article": WorkKind.ARTICLE,
    "posted-content": WorkKind.ARTICLE,
    "book": WorkKind.BOOK,
    "monograph": WorkKind.BOOK,
    "edited-book": WorkKind.BOOK,
    "reference-book": WorkKind.BOOK,
    "book-chapter": WorkKind.CHAPTER,
    "book-section": WorkKind.CHAPTER,
    "book-part": WorkKind.CHAPTER,
    "reference-entry": WorkKind.CHAPTER,
    "proceedings-article": WorkKind.CONFERENCE,
    "dissertation": WorkKind.THESIS,
    "report": WorkKind.REPORT,
    "dataset": WorkKind.DATASET,
}

_ISSUED_WHOLE: Final = frozenset({WorkKind.BOOK, WorkKind.THESIS, WorkKind.REPORT})
"""Kinds that appear in nothing else, so that their venue is their publisher."""


def _crossref_names(value: object) -> tuple[Name, ...]:
    if not isinstance(value, list):
        return ()
    names = (
        Name(
            given=_line(person.get("given")) or "",
            family=_line(person.get("family")) or "",
            literal="" if person.get("family") else _line(person.get("name")) or "",
        )
        for person in value[:MAX_NAMES]
        if isinstance(person, dict)
    )
    return tuple(name for name in names if name.family or name.literal)


def from_crossref(record: Mapping[str, Any], doi: str) -> Work | None:
    title = _first(record.get("title"))
    if title is None:
        return None
    subtitle = _first(record.get("subtitle"))
    if subtitle and subtitle.casefold() not in title.casefold():
        title = f"{title}: {subtitle}"
    kind = _CROSSREF_KINDS.get(text_field(record, "type"), WorkKind.MISC)
    # The printed issue's date is the one its volume and pages belong to; the online date can be
    # the year before.
    published_on = next(
        (
            date
            for name in ("published-print", "published", "issued")
            if (date := _crossref_date(record.get(name))) is not None
        ),
        None,
    )
    publisher = _line(record.get("publisher"))
    journal = _first(record.get("container-title"))
    return Work(
        title=title,
        kind=kind,
        authors=_crossref_names(record.get("author")),
        editors=_crossref_names(record.get("editor")),
        year=_year(published_on),
        published_on=published_on,
        venue=publisher if kind in _ISSUED_WHOLE else journal,
        volume=_line(record.get("volume")),
        issue=_line(record.get("issue")),
        pages=_line(record.get("page")),
        publisher=publisher,
        place=_line(record.get("publisher-location")),
        edition=_line(record.get("edition-number")),
        doi=doi,
        url=f"https://doi.org/{doi}",
        abstract=clean_abstract(record.get("abstract")) or None,
    )


def _crossref_date(value: object) -> str | None:
    parts = value.get("date-parts") if isinstance(value, dict) else None
    return (
        _dated(parts[0])
        if isinstance(parts, list) and parts and isinstance(parts[0], list)
        else None
    )


_DATACITE_KINDS: Final[Mapping[str, WorkKind]] = {
    "journalarticle": WorkKind.ARTICLE,
    "preprint": WorkKind.ARTICLE,
    "book": WorkKind.BOOK,
    "bookchapter": WorkKind.CHAPTER,
    "conferencepaper": WorkKind.CONFERENCE,
    "dissertation": WorkKind.THESIS,
    "report": WorkKind.REPORT,
    "dataset": WorkKind.DATASET,
}


def _datacite_names(value: object) -> tuple[Name, ...]:
    if not isinstance(value, list):
        return ()
    names: list[Name] = []
    for person in value[:MAX_NAMES]:
        if not isinstance(person, dict):
            continue
        family = _line(person.get("familyName"))
        if family:
            names.append(Name(given=_line(person.get("givenName")) or "", family=family))
        elif literal := _line(person.get("name")):
            names.append(Name(literal=literal))
    return tuple(names)


def _listed(value: object) -> list[dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def from_datacite(record: Mapping[str, Any], doi: str) -> Work | None:
    title = next(
        (line for entry in _listed(record.get("titles")) if (line := _line(entry.get("title")))),
        None,
    )
    if title is None:
        return None
    types = record.get("types")
    kind = (
        _DATACITE_KINDS.get(text_field(types, "resourceTypeGeneral").casefold(), WorkKind.MISC)
        if isinstance(types, dict)
        else WorkKind.MISC
    )
    published_on = next(
        (
            date
            for entry in _listed(record.get("dates"))
            if entry.get("dateType") == "Issued" and (date := _date_text(entry.get("date")))
        ),
        None,
    )
    year = int_field(record, "publicationYear") or _year(published_on)
    stated = record.get("publisher")
    publisher = _line(stated.get("name") if isinstance(stated, dict) else stated)
    container = record.get("container")
    within: Mapping[str, Any] = container if isinstance(container, dict) else {}
    first, last = _line(within.get("firstPage")), _line(within.get("lastPage"))
    return Work(
        title=title,
        kind=kind,
        authors=_datacite_names(record.get("creators")),
        editors=_datacite_names(
            [
                entry
                for entry in _listed(record.get("contributors"))
                if entry.get("contributorType") == "Editor"
            ]
        ),
        year=year,
        published_on=published_on or (str(year) if year else None),
        venue=publisher if kind in _ISSUED_WHOLE else _line(within.get("title")) or publisher,
        volume=_line(within.get("volume")),
        issue=_line(within.get("issue")),
        pages=f"{first}-{last}" if first and last and first != last else first,
        publisher=publisher,
        edition=None,
        doi=doi,
        url=f"https://doi.org/{doi}",
        abstract=next(
            (
                text
                for entry in _listed(record.get("descriptions"))
                if entry.get("descriptionType") == "Abstract"
                and (text := clean_abstract(entry.get("description")))
            ),
            None,
        ),
    )


def from_page(page: tuple[str, str]) -> Work | None:
    """What a page's own tags say it is, or `None` where it states no title or cannot be read.

    One argument, because it runs in a reader process (`reader.MarkupReader.run`)."""
    body, address = page
    tree = sanitize.parse(body)
    if tree is None:
        return None
    tags: dict[str, list[str]] = {}
    for element in tree.iter("meta"):
        key = (element.get("name") or element.get("property") or "").strip().casefold()
        content = _line(element.get("content"))
        if content and len(tags.setdefault(key, [])) < MAX_NAMES:
            tags[key].append(content)

    def tag(*names: str) -> str | None:
        return next((tags[name][0] for name in names if tags.get(name)), None)

    doi = next(
        (
            found
            for name in ("citation_doi", "dc.identifier", "prism.doi")
            for value in tags.get(name, ())
            if (found := normalise_doi(value)) is not None
        ),
        None,
    )
    try:
        read = extract_metadata(body, default_url=address)
    except Exception:  # it raises on markup it did not expect, such as a page that is one frame
        logger.warning("A page's own description could not be read", exc_info=True)
        return None
    title = tag("citation_title") or _line(read.title)
    if title is None:
        return None
    journal = tag("citation_journal_title")
    book = tag("citation_inbook_title", "citation_conference_title")
    written = _date_text(tag("citation_publication_date", "citation_date")) or _date_text(read.date)
    authors = tags.get("citation_author") or (read.author or "").split("; ")
    first, last = tag("citation_firstpage"), tag("citation_lastpage")
    kind = WorkKind.WEBPAGE
    if journal:
        kind = WorkKind.ARTICLE
    elif book:
        kind = WorkKind.CONFERENCE if tag("citation_conference_title") else WorkKind.CHAPTER
    elif tag("citation_dissertation_institution"):
        kind = WorkKind.THESIS
    return Work(
        title=title,
        kind=kind,
        authors=tuple(_written_name(name) for author in authors if (name := _line(author))),
        year=_year(written),
        published_on=written,
        venue=journal or book or tag("citation_dissertation_institution") or _line(read.sitename),
        volume=tag("citation_volume"),
        issue=tag("citation_issue"),
        pages=f"{first}-{last}" if first and last and first != last else first,
        publisher=tag("citation_publisher"),
        doi=doi,
        url=address,
    )


def _written_name(name: str) -> Name:
    """A name as a page's tags write it: `Family, Given`, or whole."""
    family, _, given = name.partition(",")
    if given.strip() and "," not in given:
        return Name(given=given.strip(), family=family.strip())
    return Name(literal=name)


__all__ = [
    "LookupFailure",
    "Name",
    "Work",
    "WorkFinder",
    "WorkKind",
    "WorkLookupError",
    "doi_in_address",
    "from_crossref",
    "from_datacite",
    "from_page",
    "paper_at",
]
