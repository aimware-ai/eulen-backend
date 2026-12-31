"""What an account has agreed to, and what it still has to (§5.7).

An account exists from its first authenticated request, whichever way the person signed up, so
there is one place to ask and one record of the answer: the Terms, the Privacy Policy, processing
outside the Kingdom, and being 18 or over, in the version and the language they were shown in.

**Required until the version in force is accepted.** That is one rule for a new account, for one
that existed before the record did, and for one that accepted a version since replaced. While it is
required, `accounts.dependencies` refuses every request that would change something, and leaves
open what a person who does not agree needs: reading, exporting, cancelling, deleting.

**Nothing works for the account by itself meanwhile either.** The Privacy Policy rests what Eulen
does with a person's data on this consent, so a scheduled task, a queued message, a weekly recap and
a study reminder each ask here first. What can wait is held and goes on once the account accepts;
what repeats is skipped.

**Only ever added to.** A row is what somebody agreed to at one moment. A second acceptance of the
same version leaves the first standing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, SQLColumnExpression, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Consent, Language

VERSION: Final = date(2026, 12, 26)
"""The version of the Terms and the Privacy Policy in force; the two share one.

It is the date the site prints on both (`DAY_IN_FORCE` in `eulen-frontend`'s
`site/src/legal-days.ts`), and it moves on the day new texts come into force there. Moved
alone, it would record a version nobody was shown."""

WEB_SEARCH_DEFAULT_VERSION: Final = date(2027, 2, 8)
"""The first version of the texts that says Eulen searches the web unless the person turns that off
(founder, 2026-12-31, §32.160). The versions before it say the opposite: only if they turn it on.

`accounts.web_search` compares what an account accepted with it, so the default reaches nobody by
the date alone. It stays where it is when `VERSION` moves on: every later version says the same."""

JORDAN: Final = ZoneInfo("Asia/Amman")
"""Where the day of a change begins: the Terms are made under Jordan's law."""


def begins(day: date) -> datetime:
    """The moment `day` begins there, for a day something comes into force on."""
    return datetime.combine(day, time.min, JORDAN)


class ConsentReason(StrEnum):
    """Why an account has to be asked."""

    NOT_GIVEN = "not_given"
    """It has accepted no version."""

    OUTDATED = "outdated"
    """It accepted a version since replaced."""


@dataclass(frozen=True, slots=True)
class Standing:
    """The newest version an account accepted, and when. Both are null where it accepted none."""

    accepted_version: date | None
    accepted_at: datetime | None

    @property
    def reason(self) -> ConsentReason | None:
        """Why the account has to be asked, or `None` where it does not.

        A version newer than the one in force counts: it is what a rolled-back release reads
        about somebody who accepted while its successor ran."""
        if self.accepted_version is None:
            return ConsentReason.NOT_GIVEN
        return ConsentReason.OUTDATED if self.accepted_version < VERSION else None


async def standing(session: AsyncSession, user_id: uuid.UUID) -> Standing:
    """What the account has accepted so far."""
    newest = (
        await session.execute(
            select(Consent.version, Consent.accepted_at)
            .where(Consent.user_id == user_id)
            .order_by(Consent.version.desc())
            .limit(1)
        )
    ).one_or_none()
    if newest is None:
        return Standing(accepted_version=None, accepted_at=None)
    return Standing(accepted_version=newest.version, accepted_at=newest.accepted_at)


def accepted(user_id: SQLColumnExpression[uuid.UUID]) -> ColumnElement[bool]:
    """`Standing.reason is None`, as a condition of a query over many accounts."""
    return exists().where(Consent.user_id == user_id, Consent.version >= VERSION)


async def accept(session: AsyncSession, user_id: uuid.UUID, *, language: Language) -> Standing:
    """Record that the account accepted the version in force, shown to it in `language`."""
    await session.execute(
        insert(Consent)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            version=VERSION,
            language=language,
            terms=True,
            privacy_policy=True,
            processing_abroad=True,
            adult=True,
            accepted_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=[Consent.user_id, Consent.version])
    )
    return await standing(session, user_id)


__all__ = [
    "VERSION",
    "WEB_SEARCH_DEFAULT_VERSION",
    "ConsentReason",
    "Standing",
    "accept",
    "accepted",
    "begins",
    "standing",
]
