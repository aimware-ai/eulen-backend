"""Keyset pagination for "mine, newest first" lists: the Library, Writer documents, card sets,
Council sessions and notifications.

**Why it is on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, B5). `workspace` pages its
Library, documents and card sets with it, and `agent` its Council sessions — two blocks, one
cursor, and neither owns it. Held in `workspace` it made `agent.router` reach sideways into a
sibling block for a helper with no workspace-specific dependency.

Nothing here reads configuration or a block's rows — it is handed the columns to order by — so
the tier's admission rule holds: two or more blocks need it and it needs nothing from one.

**Why a keyset, and why `(timestamp, id)`.** These lists are "mine, newest first", and a student
adds to the head of them while scrolling. Offset pagination skips or repeats rows whenever one is
added between two page loads, and a cursor on the timestamp alone does the same for rows sharing an
instant — an import writes hundreds in one transaction, and `created_at` is the transaction's
`now()`. The pair is a total order, so a page boundary falls between two rows and never through
one (§26.3).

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
        the database session happens to use, so it is refused rather than guessed at.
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
            return Cursor(at=at, id=uuid.UUID(identifier))
        except (binascii.Error, UnicodeError, ValueError):
            return None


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
class Page[T]:
    """One page of rows and where the next one starts, if there is one."""

    items: tuple[T, ...]
    next: Cursor | None


def paged[T](rows: Sequence[T], limit: int, position: Callable[[T], Cursor]) -> Page[T]:
    """A page of at most `limit` from `rows`, which were fetched with `LIMIT limit + 1`.

    The extra row is the evidence that another page exists; it is not returned. A final page
    therefore announces nothing, instead of pointing at an empty one. `position` reads a row's
    place in the order, and is applied to the last row the page *does* return.
    """
    items = tuple(rows[:limit])
    return Page(items=items, next=position(items[-1]) if len(rows) > limit else None)


def announce(request: Request, response: Response, cursor: Cursor | None) -> None:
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
    "after",
    "announce",
    "paged",
    "parse",
]
