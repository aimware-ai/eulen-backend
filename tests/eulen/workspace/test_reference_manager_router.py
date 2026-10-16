"""The OAuth state-cookie binding that closes the account-linking CSRF on Zotero's and
Mendeley's callbacks (§16.1, §32.53): `state` alone (a value Redis maps to whoever called
`/connect`) is not proof that the browser now hitting `/callback` is the one that started
the flow — the cookie is.
"""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import Response

from eulen.workspace.reference_manager_router import (
    _MENDELEY_STATE_COOKIE,
    _ZOTERO_STATE_COOKIE,
    StateMismatchError,
    _set_state_cookie,
    _verify_state_cookie,
)


def _request_with_cookie(cookie_name: str, cookie_value: str | None) -> Request:
    headers = []
    if cookie_value is not None:
        headers.append((b"cookie", f"{cookie_name}={cookie_value}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/v1/reference-managers/zotero/callback",
        "headers": headers,
        "query_string": b"",
    }
    return Request(scope)


def test_a_matching_cookie_is_accepted() -> None:
    request = _request_with_cookie(_ZOTERO_STATE_COOKIE, "abc123")
    _verify_state_cookie(request, _ZOTERO_STATE_COOKIE, "abc123")


def test_a_state_with_a_non_ascii_character_is_a_mismatch_not_an_error() -> None:
    """`secrets.compare_digest` refuses a non-ASCII `str` with a `TypeError`, and both values are
    attacker-controlled: the callback is unauthenticated, so this was an unhandled 500 on demand."""
    with pytest.raises(StateMismatchError):
        _verify_state_cookie(
            _request_with_cookie(_ZOTERO_STATE_COOKIE, "abc123"), _ZOTERO_STATE_COOKIE, "abc\u00e9"
        )
    with pytest.raises(StateMismatchError):
        _verify_state_cookie(
            _request_with_cookie(_ZOTERO_STATE_COOKIE, "abc\u00e9"), _ZOTERO_STATE_COOKIE, "abc123"
        )


def test_a_missing_cookie_is_refused() -> None:
    request = _request_with_cookie(_ZOTERO_STATE_COOKIE, None)
    with pytest.raises(StateMismatchError):
        _verify_state_cookie(request, _ZOTERO_STATE_COOKIE, "abc123")


def test_a_mismatched_cookie_is_refused() -> None:
    """The attacker's own `/connect` call sets a cookie for *their* browser, binding
    Redis's `state -> user_id` mapping to the attacker's account. A victim who never
    called `/connect` in this browser has no cookie at all — or, if they happen to have
    an unrelated flow of their own in flight, a *different* value — either way the
    values disagree and the exchange must be refused rather than silently attributed."""
    with pytest.raises(StateMismatchError):
        _verify_state_cookie(
            _request_with_cookie(_ZOTERO_STATE_COOKIE, "victims-own-state"),
            _ZOTERO_STATE_COOKIE,
            "attackers-state",
        )


def test_a_non_ascii_state_is_a_mismatch_not_a_type_error() -> None:
    """`state` comes from a query parameter, so it need not be ASCII. `secrets.compare_digest`
    refuses a non-ASCII `str`, and the `TypeError` it raised was not an `ApiError`, so a
    forged state answered an unauthenticated `500` instead of the refusal it earns — the
    comparison is over UTF-8 bytes now (§21.2)."""
    request = _request_with_cookie(_ZOTERO_STATE_COOKIE, "abc123")
    with pytest.raises(StateMismatchError):
        _verify_state_cookie(request, _ZOTERO_STATE_COOKIE, "état")


def test_the_cookie_is_set_http_only_secure_and_samesite_lax() -> None:
    """`SameSite=Lax` (not `Strict`) is load-bearing: the vendor's own redirect back to
    our callback is a cross-site top-level `GET`, which `Strict` would drop the cookie
    on — defeating the whole mechanism on the one request it exists to protect."""
    response = Response()
    _set_state_cookie(response, _MENDELEY_STATE_COOKIE, "some-state")
    set_cookie_header = response.headers["set-cookie"]
    assert "HttpOnly" in set_cookie_header
    assert "Secure" in set_cookie_header
    assert "samesite=lax" in set_cookie_header.lower()
    assert "some-state" in set_cookie_header
