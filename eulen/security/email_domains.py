"""Email-domain classification: disposable, institutional, or neither (§5.1, §32.16).

Two checks run against one address at account creation, and **neither blocks
registration**:

- **A maintained disposable-domain blocklist**, refreshed by a scheduled job. A hit is
  an *abuse signal* (§6.3), never a rejection: the list is imperfect, and a false
  positive would lock out a real student for a pattern this backend cannot verify.
- **A structural heuristic for institutional-looking domains** — `*.edu`, `*.edu.*`,
  `*.ac.*`. A hit is stored as `users.institutional_email_detected` and does nothing
  else. It unlocks nothing, changes no tier, grants no status, and is never surfaced as
  a badge or a gate. The field exists solely because Track A's `user.registered` event
  carries it (§23.2), and `tests/eulen/accounts/test_routes.py` asserts it never appears
  in an API response.

**Generic pattern matching, never a curated allowlist** (§5.1). A list of real
universities would be a list this backend has to maintain, would be wrong for every
country it had not thought about, and would make institutional detection a claim about
affiliation rather than a claim about the shape of a domain. It is only ever the latter.

**The blocklist is empty until the first refresh runs, and that is honest.** Detection is
informational, so an empty list degrades to "no disposable signal", not to a broken
signup. `configuration is not availability` (§32.44) applies here as everywhere else: a
configured list URL is not a loaded list.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

import httpx2
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base

logger = logging.getLogger(__name__)

INSTITUTIONAL_TLDS: Final[frozenset[str]] = frozenset({"edu"})
"""Top-level labels that are institutional on their own — §5.1's `*.edu`."""

INSTITUTIONAL_SECOND_LEVEL: Final[frozenset[str]] = frozenset({"edu", "ac"})
"""Second-level labels that are institutional under any country code.

§5.1's `*.edu.*` and `*.ac.*`, which is what `just.edu.jo` and `ox.ac.uk` are. The
country code itself is not enumerated: enumerating it would turn a structural heuristic
into the curated list §5.1 rules out, and would be wrong for the next country before it
was wrong for this one.
"""

LIST_FETCH_TIMEOUT_SECONDS: Final = 30.0
"""How long the refresh job waits on the list endpoint.

Generous, because this is a scheduled job with no user waiting on it and the file is
fetched once a day. A failure is retried with backoff (`eulen/worker.py`'s `retrying`, §24.3)
and leaves the previous list in
place, which is the correct degradation: a stale blocklist is a weaker signal, and an
emptied one is no signal at all.
"""

MAX_LIST_BYTES: Final = 8 * 1024 * 1024
"""Ceiling on the fetched list.

The maintained list is on the order of a hundred kilobytes. A ceiling two orders of
magnitude above that costs nothing and stops a compromised or redirected endpoint from
streaming an unbounded body into a job that would happily parse all of it.
"""

_DOMAIN: Final = re.compile(r"[\w-]+(?:\.[\w-]+)+")
"""What a line of the list has to be: labels joined by dots, and nothing else."""


class DisposableDomain(Base):
    """One domain from the maintained disposable-address list (§5.1).

    A platform table, not a user-scoped one: it describes the internet, not a student.

    The domain is the primary key rather than a surrogate id, because the domain *is*
    the identity of the row and every read is a membership test against it. A surrogate
    key would add a second identifier and an index nobody queries.
    """

    __tablename__ = "disposable_domains"

    domain: Mapped[str] = mapped_column(primary_key=True)
    """The domain in lower case, without a leading dot — `mailinator.com`."""


@dataclass(frozen=True, slots=True)
class EmailDomainClassification:
    """What the two checks found. Neither field gates anything (§5.1)."""

    domain: str
    """The address's domain, lower-cased. Empty when the address had no domain part."""

    disposable: bool
    """The domain is on the maintained blocklist. An abuse signal (§6.3), not a
    rejection."""

    institutional: bool
    """The domain matches §5.1's institutional pattern. Purely informational — stored
    for Track A's event and read by nothing else."""


def email_domain(address: str) -> str:
    """The domain part of an address, lower-cased and stripped.

    Returns `""` for anything without one. This is not address validation: the identity
    provider has already accepted and, for a verified account, proved the address. What
    is needed here is only the part after the last `@`, and an address that has none
    classifies as neither disposable nor institutional rather than raising — a
    classification step must never be the thing that fails a signup (§5.1).
    """
    _, separator, domain = address.rpartition("@")
    if not separator:
        return ""
    return domain.strip().lower().rstrip(".")


def is_institutional(domain: str) -> bool:
    """§5.1's structural heuristic: `*.edu`, `*.edu.*`, `*.ac.*`.

    A bare `edu` or `ac` with no organisation label in front of it is not institutional:
    the pattern is *something* under an academic label, and a single-label domain cannot
    be an address's domain in practice anyway.
    """
    labels = [label for label in domain.split(".") if label]
    if len(labels) < 2:
        return False
    if labels[-1] in INSTITUTIONAL_TLDS:
        return True
    return len(labels) >= 3 and labels[-2] in INSTITUTIONAL_SECOND_LEVEL


def parse_domain_list(body: str) -> frozenset[str]:
    """Parse the maintained list: one domain per line, `#` comments, blanks ignored.

    Tolerant on purpose. The list is a third-party file that this backend does not
    control the format of, and a stray comment or a trailing blank line must not empty
    the blocklist. Anything that does not look like a domain (`_DOMAIN`) is dropped rather
    than stored, so a fetched error page parses to nothing and the refresh below then
    refuses to apply it.
    """
    lines = (raw.split("#", 1)[0].strip().lower().rstrip(".") for raw in body.splitlines())
    return frozenset(line for line in lines if _DOMAIN.fullmatch(line))


class DisposableDomainRepository:
    """Reads and replaces the blocklist within a caller-supplied session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def contains(self, domain: str) -> bool:
        """Whether `domain` is on the list. `False` for an empty domain."""
        if not domain:
            return False
        found = await self._session.scalar(
            select(DisposableDomain.domain).where(DisposableDomain.domain == domain)
        )
        return found is not None

    async def count(self) -> int:
        """How many domains the list currently holds.

        The only reading of what is *stored* after a `replace` — `replace` returns how many it
        was handed, not how many it left behind — so the suite that proves a refresh changed
        something reads this (`tests/eulen/security/test_email_domains.py`, the idempotency and
        the empty-list cases). The refresh job logs `replace`'s own return instead.
        """
        result = await self._session.scalars(select(DisposableDomain.domain))
        return len(result.all())

    async def replace(self, domains: Iterable[str]) -> int:
        """Make the stored list exactly `domains`, and return how many that is.

        A differential replace rather than a truncate-and-insert: the delete and the
        insert run in the caller's transaction, so at no point is there a committed
        state in which the blocklist is empty. A truncate would open exactly that
        window, and a signup landing inside it would silently miss a disposable domain.

        Insertion is `ON CONFLICT DO NOTHING` so that a concurrent refresh — two workers
        that both picked up the job, which §24.3 assumes can happen — is idempotent
        rather than a constraint violation.
        """
        incoming = sorted(set(domains))
        await self._session.execute(
            delete(DisposableDomain).where(DisposableDomain.domain.not_in(incoming))
            if incoming
            else delete(DisposableDomain)
        )
        if incoming:
            await self._session.execute(
                insert(DisposableDomain)
                .values([{"domain": domain} for domain in incoming])
                .on_conflict_do_nothing(index_elements=[DisposableDomain.domain])
            )
        return len(incoming)


class UnusableDomainListError(RuntimeError):
    """What was fetched is not the list: it holds no domains, or runs past `MAX_LIST_BYTES`.

    Refusing to apply it is the point. An endpoint that has been redirected, rate-
    limited, or replaced with an error page parses to zero domains, and applying that
    would silently disarm the blocklist — a signal that fails closed to "no signal" is
    the failure this exception exists to make loud (§24.3). A body cut off at the ceiling
    would do the same to every domain past the cut.
    """

    def __init__(self, url: str, why: str) -> None:
        super().__init__(
            f"The disposable-domain list at {url} {why}; the stored list is left unchanged."
        )


async def fetch_domain_list(client: httpx2.AsyncClient, url: str) -> frozenset[str]:
    """Fetch and parse the maintained list, refusing what is not one.

    The body is read up to an explicit ceiling rather than trusted, because this is an
    outbound fetch of a third-party file into a parser (§21.4's posture).
    """
    body = bytearray()
    async with client.stream("GET", url, timeout=LIST_FETCH_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > MAX_LIST_BYTES:
                raise UnusableDomainListError(url, "ran past its ceiling")
    domains = parse_domain_list(body.decode("utf-8", errors="replace"))
    if not domains:
        raise UnusableDomainListError(url, "held no domains")
    return domains
