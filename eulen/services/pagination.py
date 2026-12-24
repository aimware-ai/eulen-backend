"""Keyset pagination for "mine, newest first" lists: the Library, Writer documents, card sets,
standing tasks and notifications.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B5). `workspace` pages its
Library, documents and card sets with it, and `agent` its standing tasks — two blocks, one
cursor, and neither owns it. Held in `workspace` it made `agent.router` reach sideways into a
sibling block for a helper with no workspace-specific dependency.

Nothing here reads configuration or a block's rows — it is handed the columns to order by — so
the tier's admission rule holds: two or more blocks need it and it needs nothing from one.

**Why a keyset, and why `(timestamp, id)`.** These lists are "mine, newest first", and a student
adds to the head of them while scrolling. Offset pagination skips or repeats rows whenever one is
added between two page loads, and a cursor on the timestamp alone does the same for rows sharing an
instant — an import writes hundreds in one transaction, and `created_at` is the transaction's
`now()`. The pair is a total order, so a page boundary falls between two rows and never through
one (§26.3). A history ordered by a counter rather than an instant — a Writer document's
revisions — pages the same way on `(counter, id)` (`SequenceCursor`).

**The cursor is opaque and means nothing a caller can use.** It carries a position, not an
authorization: every query that takes one still filters on the caller's `user_id`, so a forged or
borrowed cursor can at worst start a list somewhere else in the caller's own rows. A value that is
not one this module produced is refused (`422`) rather than treated as "from the start", which
would turn a client bug into a silent restart of the list.

**The response body does not change.** These routes return a bare array and clients already read
it, so the next page is announced where HTTP puts it: an RFC 8288 `Link: <…>; rel="next"` header
(the page's own URL with `cursor` replaced), and the same cursor on `X-Next-Cursor` for a client
that would rather not parse one. A response without either is the last page. `limit` has always
meant "at most this many" and still does; omitting both parameters returns the first
`DEFAULT_PAGE_SIZE`, as before.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Final

from fastapi import Query, Request, Response
from sqlalchemy import ColumnElement, literal, tuple_
from sqlalchemy.orm import InstrumentedAttribute

from eulen.accounts import errors

DEFAULT_PAGE_SIZE: Final = 50
"""What a list returned before it could be paged, and what it still returns by default."""

MAX_PAGE_SIZE: Final = 100
"""The most one page may carry. A larger `limit` is refused rather than clamped: a client that
asked for 500 and received 100 would believe it had the whole list."""

NEXT_CURSOR_HEADER: Final = "X-Next-Cursor"

Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)]
CursorParameter = Annotated[str | None, Query(max_length=256)]


@dataclass(frozen=True, slots=True)
class Cursor:
    """A position in a newest-first list: the last row a page returned."""

    at: datetime
    id: uuid.UUID

    def encode(self) -> str:
        raw = f"{self.at.astimezone(UTC).isoformat()}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def decode(value: str) -> Cursor | None:
        """The cursor `value` encodes, or `None` where this module did not produce it.

        Strict on every part: a timestamp with no offset would be compared in whatever zone
        the database session happens to use, so it is refused rather than guessed at, and one
        with no UTC form is no instant a row could hold.
        """
        try:
            padded = value + "=" * (-len(value) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            instant, separator, identifier = raw.partition("|")
            if not separator:
                return None
            at = datetime.fromisoformat(instant)
            if at.tzinfo is None:
                return None
            return Cursor(at=at.astimezone(UTC), id=uuid.UUID(identifier))
        except (binascii.Error, UnicodeError, ValueError, OverflowError):
            return None


@dataclass(frozen=True, slots=True)
class SequenceCursor:
    """A position in a list ordered by a per-parent counter, highest first: the last row a page
    returned.

    For a history whose order is a counter rather than an instant — a document's revisions are
    ordered by `sequence`, because two written in one transaction share `created_at` exactly
    (`DocumentRevision.sequence`). The id breaks a tie the counter cannot be relied on to: a
    counter is only as unique as every writer of it has been. Encoded with its own prefix, so a
    `Cursor` is never read as one of these, nor one of these as a `Cursor`.
    """

    sequence: int
    id: uuid.UUID

    def encode(self) -> str:
        raw = f"{_SEQUENCE_PREFIX}{self.sequence}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def decode(value: str) -> SequenceCursor | None:
        """The cursor `value` encodes, or `None` where this module did not produce it."""
        try:
            padded = value + "=" * (-len(value) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            if not raw.startswith(_SEQUENCE_PREFIX):
                return None
            number, separator, identifier = raw[len(_SEQUENCE_PREFIX) :].partition("|")
            if not separator or not number.isdigit() or int(number) > _SEQUENCE_MAX:
                return None
            return SequenceCursor(sequence=int(number), id=uuid.UUID(identifier))
        except (binascii.Error, UnicodeError, ValueError):
            return None


_SEQUENCE_PREFIX: Final = "seq:"

_SEQUENCE_MAX: Final = 2**31 - 1
"""The most a counter's `integer` column holds. The driver refuses to send it a larger one."""


def parse_sequence(value: str | None) -> SequenceCursor | None:
    """`parse`, for a list ordered by a counter: `None` for the first page, or a `422`."""
    if value is None:
        return None
    cursor = SequenceCursor.decode(value)
    if cursor is None:
        raise errors.invalid_scope("malformed cursor")
    return cursor


def after_sequence(
    sequence: InstrumentedAttribute[int],
    identifier: InstrumentedAttribute[uuid.UUID],
    cursor: SequenceCursor | None,
) -> list[ColumnElement[bool]]:
    """`after`, for `(sequence DESC, id DESC)` order — empty for the first page."""
    if cursor is None:
        return []
    return [
        tuple_(sequence, identifier)
        < tuple_(
            literal(cursor.sequence, type_=sequence.type),
            literal(cursor.id, type_=identifier.type),
        )
    ]


def parse(value: str | None) -> Cursor | None:
    """The cursor a request carried, `None` for the first page, or a `422` for a bad one."""
    if value is None:
        return None
    cursor = Cursor.decode(value)
    if cursor is None:
        raise errors.invalid_scope("malformed cursor")
    return cursor


def after(
    at: InstrumentedAttribute[datetime],
    identifier: InstrumentedAttribute[uuid.UUID],
    cursor: Cursor | None,
) -> list[ColumnElement[bool]]:
    """The predicate selecting rows strictly after `cursor` in `(at DESC, id DESC)` order —
    empty for the first page. Row-value comparison, so Postgres walks the same index it orders
    by instead of evaluating an `OR` per row.

    The cursor's values are bound with the columns' own types. A bare timezone-aware literal
    would be bound as `timestamp without time zone`, which asyncpg refuses to receive an offset
    for."""
    if cursor is None:
        return []
    return [
        tuple_(at, identifier)
        < tuple_(literal(cursor.at, type_=at.type), literal(cursor.id, type_=identifier.type))
    ]


@dataclass(frozen=True, slots=True)
class Page[T, C: (Cursor, SequenceCursor) = Cursor]:
    """One page of rows and where the next one starts, if there is one."""

    items: tuple[T, ...]
    next: C | None


def paged[T, C: (Cursor, SequenceCursor)](
    rows: Sequence[T], limit: int, position: Callable[[T], C]
) -> Page[T, C]:
    """A page of at most `limit` from `rows`, which were fetched with `LIMIT limit + 1`.

    The extra row is the evidence that another page exists; it is not returned. A final page
    therefore announces nothing, instead of pointing at an empty one. `position` reads a row's
    place in the order, and is applied to the last row the page *does* return.
    """
    items = tuple(rows[:limit])
    return Page(items=items, next=position(items[-1]) if len(rows) > limit else None)


def announce(request: Request, response: Response, cursor: Cursor | SequenceCursor | None) -> None:
    """Put the next page's address on `response`, if there is a next page."""
    if cursor is None:
        return
    token = cursor.encode()
    next_url = request.url.include_query_params(cursor=token)
    response.headers["Link"] = f'<{next_url}>; rel="next"'
    response.headers[NEXT_CURSOR_HEADER] = token


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "NEXT_CURSOR_HEADER",
    "Cursor",
    "CursorParameter",
    "Limit",
    "Page",
    "SequenceCursor",
    "after",
    "after_sequence",
    "announce",
    "paged",
    "parse",
    "parse_sequence",
]
