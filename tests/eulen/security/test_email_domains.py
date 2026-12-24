"""§5.1's two email-domain checks, and the scheduled list refresh.

The property that matters most here is a negative one: **neither check blocks
registration.** §5.1 is explicit that a disposable-domain hit is an abuse signal rather
than a rejection, because the list is imperfect and a false positive would lock out a
real student. `tests/eulen/security/test_abuse.py` holds the end-to-end version of that
against the real signup path; what is asserted here is the classification itself, the
heuristic's edges, and the refresh job's refusal to empty a list it could not fetch.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.security.email_domains import (
    DisposableDomain,
    DisposableDomainRepository,
    UnusableDomainListError,
    email_domain,
    fetch_domain_list,
    is_institutional,
    parse_domain_list,
)

# ------------------------------------------------------------------ domain parsing ---


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("student@example.com", "example.com"),
        ("Student@Example.COM", "example.com"),
        ("  student@example.com  ", "example.com"),
        ("student@example.com.", "example.com"),
        ("first+tag@sub.example.edu.jo", "sub.example.edu.jo"),
        ("weird@name@example.com", "example.com"),
        ("no-at-sign", ""),
        ("", ""),
    ],
)
def test_the_domain_is_taken_from_after_the_last_at(address: str, expected: str) -> None:
    """Not address validation — the provider has already accepted the address, and for a
    verified account proved it. A classification step must never be the thing that fails
    a signup, so anything without a domain classifies as neither rather than raising."""
    assert email_domain(address) == expected


# ---------------------------------------------------------- institutional heuristic ---


@pytest.mark.parametrize(
    "domain",
    [
        "mit.edu",
        "cs.stanford.edu",
        "just.edu.jo",
        "ju.edu.jo",
        "ox.ac.uk",
        "u-tokyo.ac.jp",
    ],
)
def test_institutional_shapes_are_detected(domain: str) -> None:
    """§5.1's `*.edu`, `*.edu.*` and `*.ac.*`. Generic pattern matching, never a curated
    allowlist — a list of real universities would be wrong for every country nobody
    thought about, and would make this a claim about affiliation rather than about the
    shape of a domain."""
    assert is_institutional(domain) is True


@pytest.mark.parametrize(
    "domain",
    ["example.com", "gmail.com", "education.com", "edu", "ac", "", "student.edu.jo.example.com"],
)
def test_ordinary_domains_are_not_institutional(domain: str) -> None:
    """`education.com` is the one worth naming: a substring check would match it, and a
    label check does not."""
    assert is_institutional(domain) is False


# ----------------------------------------------------------------- list parsing ---


def test_the_list_format_is_parsed_tolerantly() -> None:
    """A third-party file this backend does not control the format of. A stray comment
    or a trailing blank must not empty the blocklist."""
    parsed = parse_domain_list(
        """
        # a comment
        mailinator.com
        GUERRILLAMAIL.COM
        tempmail.net   # trailing comment

        10minutemail.com.
        """
    )

    assert parsed == frozenset(
        {"mailinator.com", "guerrillamail.com", "tempmail.net", "10minutemail.com"}
    )


@pytest.mark.parametrize(
    "page",
    [
        "<html><body>Not Found</body></html>",
        "<html>\n<title>list.test</title>\n</html>",
        '{"message":"rate.limited"}',
        "https://list.test/moved",
        "no dots here\nspace in it .com",
    ],
)
def test_anything_that_is_not_a_domain_is_dropped(page: str) -> None:
    """An error page parses to nothing, which is what lets the fetch below refuse to apply
    it rather than silently disarming the signal: one line of it taken for a domain would
    replace the whole list."""
    assert parse_domain_list(page) == frozenset()


# --------------------------------------------------------------------- the store ---


async def test_a_domain_on_the_list_is_recognised(session: AsyncSession) -> None:
    repository = DisposableDomainRepository(session)
    await repository.replace(["mailinator.com", "tempmail.net"])

    assert await repository.contains("mailinator.com") is True
    assert await repository.contains("example.com") is False


async def test_an_empty_domain_is_never_on_the_list(session: AsyncSession) -> None:
    """An address with no domain part must not match a row, and must not cost a query
    that could match one by accident."""
    assert await DisposableDomainRepository(session).contains("") is False


async def test_replacing_the_list_removes_what_is_no_longer_on_it(
    session: AsyncSession,
) -> None:
    """A domain that a maintainer removed — because it was a false positive — has to
    stop being a signal, or the list only ever grows."""
    repository = DisposableDomainRepository(session)
    await repository.replace(["gone.com", "staying.com"])

    await repository.replace(["staying.com", "new.com"])

    stored = set((await session.execute(select(DisposableDomain.domain))).scalars())
    assert stored == {"staying.com", "new.com"}


async def test_replacing_with_the_same_list_is_idempotent(session: AsyncSession) -> None:
    """§24.3 assumes at-least-once execution, so two workers running the refresh must
    produce one outcome rather than a constraint violation."""
    repository = DisposableDomainRepository(session)
    await repository.replace(["mailinator.com"])

    assert await repository.replace(["mailinator.com"]) == 1
    assert await repository.count() == 1


async def test_replacing_with_nothing_empties_the_list(session: AsyncSession) -> None:
    """Reachable only from a caller that has already decided the empty list is correct.
    The refresh job never is one — `fetch_domain_list` refuses a list with no domains."""
    repository = DisposableDomainRepository(session)
    await repository.replace(["mailinator.com"])

    assert await repository.replace([]) == 0
    assert await repository.count() == 0


# ---------------------------------------------------------------------- the fetch ---


def _client(handler: object) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # type: ignore[arg-type]


async def test_the_list_is_fetched_and_parsed() -> None:
    client = _client(lambda _r: httpx2.Response(200, text="mailinator.com\ntempmail.net\n"))

    assert await fetch_domain_list(client, "https://list.test/blocklist.conf") == frozenset(
        {"mailinator.com", "tempmail.net"}
    )


async def test_an_empty_parse_refuses_to_become_an_empty_list() -> None:
    """The most important assertion in this module.

    An endpoint that has been redirected, rate-limited or replaced with an error page
    parses to zero domains, and applying that would silently disarm the blocklist. A
    signal that fails closed to "no signal" fails invisibly, so it is made loud instead
    and left to ARQ's retry (§24.3).
    """
    client = _client(lambda _r: httpx2.Response(200, text="<html>404</html>"))

    with pytest.raises(UnusableDomainListError):
        await fetch_domain_list(client, "https://list.test/blocklist.conf")


async def test_a_failed_fetch_raises_rather_than_returning_nothing() -> None:
    client = _client(lambda _r: httpx2.Response(503))

    with pytest.raises(httpx2.HTTPError):
        await fetch_domain_list(client, "https://list.test/blocklist.conf")


async def test_a_body_past_the_ceiling_is_refused_and_left_unread() -> None:
    """§21.4's posture for an outbound fetch of a third-party file into a parser. Refused rather
    than cut to size, because a list cut short drops every domain past the cut."""
    pieces = iter([b"mailinator.com\n" * 100_000] * 20)

    async def body() -> AsyncIterator[bytes]:
        for piece in pieces:
            yield piece

    client = _client(lambda _r: httpx2.Response(200, content=body()))

    with pytest.raises(UnusableDomainListError):
        await fetch_domain_list(client, "https://list.test/blocklist.conf")
    assert next(pieces, None) is not None
