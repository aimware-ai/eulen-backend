"""The tier's keyset pagination: the cursor, the page, and the headers that announce the next.

Pure — no database. What the lists do with a cursor against real rows is in
`tests/eulen/workspace/test_pagination_lists.py`.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi import Request, Response

from eulen.accounts.errors import ApiError
from eulen.services import pagination

AT = datetime(2026, 10, 13, 12, 30, 45, 123456, tzinfo=UTC)
ID = uuid.UUID("3f0c2a1e-8d44-4c55-9a60-2b1b7d3c9e10")


def test_a_cursor_round_trips_exactly() -> None:
    cursor = pagination.Cursor(AT, ID)

    assert pagination.Cursor.decode(cursor.encode()) == cursor


def test_a_cursor_keeps_the_microseconds_a_page_boundary_depends_on() -> None:
    """Rows written a microsecond apart must still order, so the cursor cannot round."""
    later = pagination.Cursor(AT + timedelta(microseconds=1), ID)

    decoded = pagination.Cursor.decode(later.encode())

    assert decoded is not None
    assert decoded.at > AT


def test_a_cursor_in_another_offset_names_the_same_instant() -> None:
    amman = timezone(timedelta(hours=3))
    cursor = pagination.Cursor(AT.astimezone(amman), ID)

    decoded = pagination.Cursor.decode(cursor.encode())

    assert decoded is not None
    assert decoded.at == AT


def test_an_encoded_cursor_is_url_safe_and_unpadded() -> None:
    token = pagination.Cursor(AT, ID).encode()

    assert "=" not in token
    assert all(character.isalnum() or character in "-_" for character in token)


def _token(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not-base64!!",
        "é",  # non-ASCII cannot be base64 at all
        _token("no separator here"),
        _token(f"2026-10-13T12:30:45|{ID}"),  # no offset: the zone would be guessed
        _token(f"yesterday|{ID}"),
        _token("2026-10-13T12:30:45+00:00|not-a-uuid"),
        _token("2026-10-13T12:30:45+00:00|"),
        _token(f"0001-01-01T00:00:00+14:00|{ID}"),  # before the first instant UTC can name
        base64.urlsafe_b64encode(b"\xff\xfe|\xff").decode(),  # not UTF-8
    ],
)
def test_a_value_this_module_did_not_produce_is_not_a_cursor(value: str) -> None:
    assert pagination.Cursor.decode(value) is None


def test_a_sequence_cursor_round_trips_exactly() -> None:
    cursor = pagination.SequenceCursor(7, ID)

    assert pagination.SequenceCursor.decode(cursor.encode()) == cursor


@pytest.mark.parametrize(
    "value",
    [
        pagination.Cursor(AT, ID).encode(),
        _token(f"seq:|{ID}"),
        _token(f"seq:-1|{ID}"),
        _token(f"seq:2147483648|{ID}"),  # one past what the counter's column holds
        _token("seq:7|not-a-uuid"),
    ],
)
def test_a_value_this_module_did_not_produce_is_not_a_sequence_cursor(value: str) -> None:
    assert pagination.SequenceCursor.decode(value) is None


def test_no_cursor_is_the_first_page() -> None:
    assert pagination.parse(None) is None


def test_a_malformed_cursor_is_refused_rather_than_restarting_the_list() -> None:
    with pytest.raises(ApiError) as refused:
        pagination.parse("garbage")

    assert refused.value.status_code == 422


def test_the_first_page_has_no_predicate() -> None:
    from eulen.workspace.models import CardSet

    assert pagination.after(CardSet.created_at, CardSet.id, None) == []


def test_a_cursor_predicate_compares_the_pair_with_the_columns_own_types() -> None:
    """A timezone-aware literal bound as `timestamp without time zone` is refused by asyncpg."""
    from sqlalchemy.dialects import postgresql

    from eulen.workspace.models import CardSet

    (predicate,) = pagination.after(CardSet.created_at, CardSet.id, pagination.Cursor(AT, ID))
    compiled = str(predicate.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]

    assert "(card_sets.created_at, card_sets.id) <" in compiled
    assert "TIMESTAMP WITHOUT TIME ZONE" not in compiled.upper()


def test_a_page_with_a_row_beyond_the_limit_points_at_the_last_row_it_returns() -> None:
    rows = [3, 2, 1]  # fetched with LIMIT 3 for a page of 2

    page = pagination.paged(rows, 2, lambda row: pagination.Cursor(AT - timedelta(seconds=row), ID))

    assert page.items == (3, 2)
    assert page.next == pagination.Cursor(AT - timedelta(seconds=2), ID)


def test_a_final_page_announces_nothing_even_when_it_is_exactly_full() -> None:
    page = pagination.paged([2, 1], 2, lambda row: pagination.Cursor(AT, ID))

    assert page.items == (2, 1)
    assert page.next is None


def test_an_empty_list_is_an_empty_final_page() -> None:
    rows: list[int] = []
    page = pagination.paged(rows, 50, lambda row: pagination.Cursor(AT, ID))

    assert page.items == ()
    assert page.next is None


def _request(query: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "server": ("api.example", 443),
            "path": "/v1/library/items",
            "query_string": query.encode(),
            "headers": [(b"host", b"api.example")],
        }
    )


def test_the_next_page_is_announced_on_link_and_x_next_cursor() -> None:
    response = Response()
    cursor = pagination.Cursor(AT, ID)

    pagination.announce(_request("limit=2&tag=cs"), response, cursor)

    token = cursor.encode()
    assert response.headers[pagination.NEXT_CURSOR_HEADER] == token
    link = response.headers["Link"]
    assert link.endswith('; rel="next"')
    assert f"cursor={token}" in link
    assert "limit=2" in link and "tag=cs" in link  # the filters ride along


def test_a_next_link_replaces_the_cursor_it_arrived_with() -> None:
    response = Response()

    pagination.announce(_request("cursor=OLD&limit=2"), response, pagination.Cursor(AT, ID))

    assert "OLD" not in response.headers["Link"]


def test_the_last_page_sets_no_headers() -> None:
    response = Response()

    pagination.announce(_request(), response, None)

    assert "Link" not in response.headers
    assert pagination.NEXT_CURSOR_HEADER not in response.headers
