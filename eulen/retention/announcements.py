"""Announcements: publishing, withdrawing, what an account sees, and its dismissals (D28).

**The backend decides what is shown and what is closed** (`components/Announcement.md`
§Remembering a dismissal). `open_for` answers both questions at once — published, not withdrawn,
and not closed by this account — so a client renders exactly what it is given and never keeps a
dismissal of its own. A notice closed on one device is absent from the next device's very first
answer, which is what keeps it from flashing there while data loads.

**A dismissal is written idempotently.** `dismiss` inserts the `(account, announcement)` pair and
does nothing when it is already there, so a repeated close, a retried request and two devices
closing at once all leave one row and all succeed; the instant recorded is the first close's,
because when a student closed something is a fact about the past (the rule
`notifications.mark_read` follows). An id that names no announcement is refused, and a withdrawn
announcement can still be dismissed: a client that drew it before the withdrawal is closing
something real.

**Deleting an account deletes its dismissals** (`departure`), in the deletion's own transaction —
the founders' instruction for this record (2026-12-03), and the same treatment an account's
reference-manager connections get. Nothing else about the account changes here: its soft delete
and the retention posture around it are `accounts.service.soft_delete`'s.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Language
from eulen.retention.models import Announcement, AnnouncementDismissal

logger = logging.getLogger(__name__)

_ARABIC_LETTER: Final = re.compile("[\N{ARABIC LETTER HAMZA}-\N{ARABIC LETTER YEH}]")
"""A letter of the Arabic alphabet. Text in the Arabic field with none is not Arabic."""

_EXCLAMATION: Final = re.compile("[!\N{FULLWIDTH EXCLAMATION MARK}]")
"""`EULEN_VOICE.md` §4.4: Eulen's voice uses no exclamation marks, in either language."""


@dataclass(frozen=True, slots=True)
class Wording:
    """One piece of an announcement's text, in both languages (§22.1)."""

    en: str
    ar: str


def _checked(wording: Wording, part: str) -> Wording:
    """`wording` with its edges trimmed, or `ValueError` saying what an operator must change.

    Mechanical, like `tests/eulen/accounts/test_copy.py`'s checks of the strings this codebase
    authors: these cannot judge whether a sentence is good, only catch the regressions a reviewer
    skims past — an empty language, the English pasted into the Arabic field, an exclamation mark.
    """
    en, ar = wording.en.strip(), wording.ar.strip()
    if not en or not ar:
        raise ValueError(f"the {part} needs both its English and its Arabic text")
    if en == ar:
        raise ValueError(f"the {part}'s Arabic text is the same as its English")
    if _ARABIC_LETTER.search(ar) is None:
        raise ValueError(f"the {part}'s Arabic text contains no Arabic letters")
    if _EXCLAMATION.search(en) or _EXCLAMATION.search(ar):
        raise ValueError(f"the {part} contains an exclamation mark, which Eulen's voice never uses")
    return Wording(en=en, ar=ar)


async def publish(
    session: AsyncSession,
    *,
    title: Wording,
    body: Wording | None,
    operator: str,
    evidence: str,
) -> Announcement:
    """Publish an announcement to every account. Does not commit.

    Shown from this transaction's commit until it is withdrawn. `ValueError` for text that fails
    `_checked`, or an act that does not say who and why.
    """
    if not operator.strip() or not evidence.strip():
        raise ValueError("a publication records who published it and why; both are required")
    checked_title = _checked(title, "title")
    checked_body = None if body is None else _checked(body, "description")
    row = Announcement(
        id=uuid.uuid4(),
        title_en=checked_title.en,
        title_ar=checked_title.ar,
        body_en=None if checked_body is None else checked_body.en,
        body_ar=None if checked_body is None else checked_body.ar,
        published_by=operator.strip(),
        publication_evidence=evidence.strip(),
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    logger.info(
        "Announcement published",
        extra={"announcement_id": str(row.id), "operator": row.published_by},
    )
    return row


async def withdraw(
    session: AsyncSession,
    announcement_id: uuid.UUID,
    *,
    operator: str,
    evidence: str,
    at: datetime,
) -> tuple[Announcement, bool] | None:
    """Stop showing an announcement. Does not commit. `None` when no such announcement exists.

    Idempotent: withdrawing a withdrawn announcement changes nothing and returns `False`, so the
    first withdrawal's instant, operator and evidence are the ones kept. The row is locked for the
    check, so two withdrawals at once record one of them rather than overwriting each other.
    """
    if not operator.strip() or not evidence.strip():
        raise ValueError("a withdrawal records who withdrew it and why; both are required")
    row = (
        await session.execute(
            select(Announcement).where(Announcement.id == announcement_id).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if row.withdrawn_at is not None:
        return row, False
    row.withdrawn_at = at
    row.withdrawn_by = operator.strip()
    row.withdrawal_evidence = evidence.strip()
    await session.flush()
    logger.info(
        "Announcement withdrawn",
        extra={"announcement_id": str(row.id), "operator": row.withdrawn_by},
    )
    return row, True


async def every_announcement(session: AsyncSession) -> Sequence[Announcement]:
    """Every announcement ever published, newest first: what an operator reads to find one."""
    result = await session.execute(
        select(Announcement).order_by(Announcement.created_at.desc(), Announcement.id)
    )
    return result.scalars().all()


async def open_for(session: AsyncSession, user_id: uuid.UUID) -> Sequence[Announcement]:
    """What `user_id` is shown: published, not withdrawn, and not dismissed by them. Newest first.

    Unpaged: the set is the operators' own short list of live notices, not something an account's
    activity grows.
    """
    dismissed = exists().where(
        AnnouncementDismissal.user_id == user_id,
        AnnouncementDismissal.announcement_id == Announcement.id,
    )
    result = await session.execute(
        select(Announcement)
        .where(Announcement.withdrawn_at.is_(None), ~dismissed)
        .order_by(Announcement.created_at.desc(), Announcement.id)
    )
    return result.scalars().all()


def title_in(row: Announcement, language: Language) -> str:
    return row.title_ar if language is Language.AR else row.title_en


def body_in(row: Announcement, language: Language) -> str | None:
    return row.body_ar if language is Language.AR else row.body_en


async def dismiss(
    session: AsyncSession, user_id: uuid.UUID, announcement_id: uuid.UUID
) -> AnnouncementDismissal | None:
    """Record that `user_id` closed `announcement_id`. Does not commit. Idempotent.

    `None` when no announcement has that id. Otherwise the dismissal — the one this call wrote, or
    the one already there. `ON CONFLICT DO NOTHING` on the primary key is what makes concurrent
    closes safe: the second insert waits for the first to commit and then writes nothing, and the
    read after it finds the first one's row.
    """
    known = await session.scalar(select(exists().where(Announcement.id == announcement_id)))
    if not known:
        return None
    await session.execute(
        pg_insert(AnnouncementDismissal)
        .values(user_id=user_id, announcement_id=announcement_id)
        .on_conflict_do_nothing(index_elements=["user_id", "announcement_id"])
    )
    row = (
        await session.execute(
            select(AnnouncementDismissal).where(
                AnnouncementDismissal.user_id == user_id,
                AnnouncementDismissal.announcement_id == announcement_id,
            )
        )
    ).scalar_one()
    await session.flush()
    return row


async def _nothing() -> None:
    return None


async def departure(
    session: AsyncSession, user_id: uuid.UUID, at: datetime
) -> Callable[[], Awaitable[None]]:
    """The account-deletion hook (`accounts.service.register_departure`): the account's
    dismissals go in the deletion's own transaction. Nothing is owed after it commits."""
    removed = (
        await session.execute(
            delete(AnnouncementDismissal)
            .where(AnnouncementDismissal.user_id == user_id)
            .returning(AnnouncementDismissal.announcement_id)
        )
    ).all()
    logger.info(
        "A deleted account's announcement dismissals removed",
        extra={"user_id": str(user_id), "dismissals_removed": len(removed)},
    )
    return _nothing


__all__ = [
    "Wording",
    "body_in",
    "departure",
    "dismiss",
    "every_announcement",
    "open_for",
    "publish",
    "title_in",
    "withdraw",
]
