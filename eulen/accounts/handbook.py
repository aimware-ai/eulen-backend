"""What a university publishes about being there: its rules, dates, systems and services.

**Published, never inferred.** Every fact and every date names the official page it was read from
and carries that page's own words (`quote`), so a reviewer can hold each one to its source without
opening it. A rule the university does not publish is not here, and nothing is filled in from
another university or from what is usual.

**The quote is evidence, and stays with the release.** It is in the bundled file and in the
database, and no model is ever shown it: what a model reads is `Fact.says`, chosen for the message
by `inference.campus`. The Arabic of a quote is also how an Arabic message finds an English fact.

**Dates are data, not sentences.** How far off a deadline is changes daily, so a date is stored as
one and the distance is worked out when it is told.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

Url = Annotated[str, StringConstraints(pattern=r"^https?://\S+$", max_length=2_000)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Statement = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=420)]
Quote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3_000)]


class Topic(StrEnum):
    """What a fact is about, which is what a message is matched to."""

    MARKS = "marks"
    ATTENDANCE = "attendance"
    EXAMS = "exams"
    APPEALS = "appeals"
    LOAD = "load"
    REGISTRATION = "registration"
    WITHDRAWAL = "withdrawal"
    STANDING = "standing"
    REPEAT = "repeat"
    GRADUATION = "graduation"
    TRANSFER = "transfer"
    CONDUCT = "conduct"
    PLACEMENT = "placement"
    TRAINING = "training"
    SYSTEMS = "systems"
    LIBRARY = "library"
    HEALTH = "health"
    SUPPORT = "support"
    HOUSING = "housing"
    TRANSPORT = "transport"
    FINANCE = "finance"
    CAMPUS = "campus"
    CONTACT = "contact"


class DateKind(StrEnum):
    """What happens on an academic date."""

    TEACHING = "teaching"
    REGISTRATION = "registration"
    ADD_DROP = "add_drop"
    WITHDRAWAL = "withdrawal"
    EXAMS = "exams"
    RESULTS = "results"
    HOLIDAY = "holiday"
    PAYMENT = "payment"
    DEFERRAL = "deferral"
    OTHER = "other"


class PageKind(StrEnum):
    """What an official page is for."""

    CALENDAR = "calendar"
    EXAMS = "exams"
    REGISTRATION = "registration"
    PORTAL = "portal"
    ELEARNING = "elearning"
    LIBRARY = "library"
    REGULATIONS = "regulations"
    PLANS = "plans"
    FAQ = "faq"
    HEALTH = "health"
    SUPPORT = "support"
    CAREER = "career"
    HOUSING = "housing"
    TRANSPORT = "transport"
    CONTACT = "contact"
    IT = "it"
    FINANCE = "finance"


class Source(BaseModel):
    """One official page or document, and when it was read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Key
    title: Text
    url: Url
    opened_on: date
    """The day a reader opened it and took the facts from it."""

    issued: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    """The year or edition the document gives itself, where it does."""


class Fact(BaseModel):
    """One rule or service, as one statement that stands on its own."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    topic: Topic
    says: Statement
    source: Key
    quote: Quote
    applies_to: Literal["bachelor", "graduate", "all"] = "all"


class AcademicDate(BaseModel):
    """One entry of the university's calendar."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    what: Text
    kind: DateKind
    term: Text
    starts: date
    ends: date | None = None
    """The last day, where it runs for more than one."""

    source: Key
    quote: Quote

    @model_validator(mode="after")
    def _in_order(self) -> AcademicDate:
        if self.ends is not None and self.ends < self.starts:
            raise ValueError("a date ends before it starts")
        return self

    @property
    def last(self) -> date:
        return self.ends or self.starts


class Page(BaseModel):
    """An official page worth sending someone to."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PageKind
    title: Text
    url: Url


class Handbook(BaseModel):
    """Everything held about being at one university."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    site: Url
    sources: tuple[Source, ...] = ()
    facts: tuple[Fact, ...] = ()
    dates: tuple[AcademicDate, ...] = ()
    pages: tuple[Page, ...] = ()

    @model_validator(mode="after")
    def _sourced(self) -> Handbook:
        problems = list(_problems(self))
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def source(self, key: str) -> Source:
        return next(source for source in self.sources if source.id == key)


_UNSTABLE: Final = ("jsessionid", "web.archive.org")
"""What an address that will not work for the next reader, or is not the university's, contains."""


def _problems(book: Handbook) -> Iterator[str]:
    """Every contradiction: a source named twice or never read, an unstable address, a repeat."""
    known: set[str] = set()
    for source in book.sources:
        if source.id in known:
            yield f"the source {source.id!r} is listed twice"
        known.add(source.id)
    for named in (*(fact.source for fact in book.facts), *(entry.source for entry in book.dates)):
        if named not in known:
            yield f"the source {named!r} is not listed"
    for url in (book.site, *(s.url for s in book.sources), *(p.url for p in book.pages)):
        if any(part in url.lower() for part in _UNSTABLE):
            yield f"{url!r} is not a lasting official address"
    said = [fact.says for fact in book.facts]
    if len(said) != len(set(said)):
        yield "a fact is listed twice"
    entries = [(entry.what, entry.term, entry.starts) for entry in book.dates]
    if len(entries) != len(set(entries)):
        yield "a date is listed twice"


__all__ = [
    "AcademicDate",
    "DateKind",
    "Fact",
    "Handbook",
    "Page",
    "PageKind",
    "Source",
    "Topic",
]
