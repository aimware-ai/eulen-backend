"""Where a student is in their own files: one reading position per student and file (§16.1).

**The place follows the student, not the browser.** The reader saves the page the student is
on as they read, and any device they open the file on next asks for it back. Owner-only by the
same predicate every read of a file applies (`library.own_file`): the student's own live, ready
Library upload or attachment, and `not_found` for anything else.

**Last read wins, decided by the database in the write itself.** A device that was offline
syncs late, and the order requests arrive in says nothing about which page the student was on
last; `read_at` — when they were on it — does. So a write is one upsert whose update applies
only where its `read_at` is later than the stored one, and the answer is the row as it stands
after it, so a client learns whether its write won without a second request. A write the
reader repeats every few seconds is one statement on one primary-key row.

**A device clock in the future is not believed.** A `read_at` more than `CLOCK_SKEW` ahead of
the server is stored as the moment it arrived: left as it was, it would win against every honest
write that followed until the real clock caught up with it, pinning the student to one page.

**Every page the student was on is kept too** (`page_reads`), because the place is one page and
reading is many: it is what "read three pages today" is counted from (§17.2, §32.142). Stamped with
the server's own instant rather than the device's `read_at`: a place may honestly be reported late,
but a day of study is never made in the past by a clock that is wrong.

**Within the default per-student request limit, by the client's own throttle.** The reader
sends at most one position write every ten seconds, plus one when the page is hidden, so a
student reading steadily spends about six of `rate_limit_per_user_per_minute`'s 120 requests a
minute (§6.4) on it. These routes therefore carry no limit of their own and are not exempted
from the shared one; a client that wrote faster would be refused `rate_limited` like any other.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from eulen.knowledge.models import CorpusDocument
from eulen.workspace import library
from eulen.workspace.models import LibraryItem, PageRead, ReadingPosition

CLOCK_SKEW: Final = timedelta(minutes=2)
"""How far ahead of the server a device's clock may run before its `read_at` is not believed:
ordinary drift between two honest clocks, and not enough to hold a student's place hostage."""


@dataclass(frozen=True, slots=True)
class Position:
    """A student's place in one file, or nowhere yet (both null)."""

    page: int | None
    read_at: datetime | None


NOWHERE: Final = Position(page=None, read_at=None)


async def _stored(session: AsyncSession, viewer_id: uuid.UUID, document_id: uuid.UUID) -> Position:
    found = await session.execute(
        select(ReadingPosition.page, ReadingPosition.read_at).where(
            ReadingPosition.document_id == document_id, ReadingPosition.user_id == viewer_id
        )
    )
    row = found.first()
    return NOWHERE if row is None else Position(page=row.page, read_at=row.read_at)


async def position(
    session: AsyncSession, viewer_id: uuid.UUID, kind: library.FileKind, file_id: uuid.UUID
) -> Position:
    """The page the student was last on in this file of theirs, or `NOWHERE`."""
    file = await library.own_file(session, viewer_id, kind, file_id)
    return await _stored(session, viewer_id, file.id)


@dataclass(frozen=True, slots=True)
class ReadingPlace:
    """Where a student can pick up again: a file of theirs, and their page in it."""

    item_id: uuid.UUID
    title: str
    page: int
    page_count: int | None
    read_at: datetime


async def unfinished(
    session: AsyncSession, viewer_id: uuid.UUID, *, course_id: uuid.UUID | None = None
) -> ReadingPlace | None:
    """The Library file the student was reading most recently and has not finished, with the page
    they were on, or `None` (§32.134): of those filed under the course, where one is named. One
    statement.

    Only a file they can open now (`library.openable_upload`). **A file last left on its last page
    is finished, so it is passed over** for the one read before it: "continue" there would open a
    page with nothing after it. A file whose page count is not known cannot be called finished and
    stays."""
    found = await session.execute(
        select(
            LibraryItem.id,
            LibraryItem.title,
            LibraryItem.page_count,
            ReadingPosition.page,
            ReadingPosition.read_at,
        )
        .join(LibraryItem, LibraryItem.id == ReadingPosition.document_id)
        .join(CorpusDocument, CorpusDocument.id == LibraryItem.id)
        .where(
            ReadingPosition.user_id == viewer_id,
            *(() if course_id is None else (LibraryItem.course_ids.contains([course_id]),)),
            or_(LibraryItem.page_count.is_(None), ReadingPosition.page < LibraryItem.page_count),
            *library.openable_upload(viewer_id),
        )
        .order_by(ReadingPosition.read_at.desc(), LibraryItem.id)
        .limit(1)
    )
    row = found.first()
    if row is None:
        return None
    return ReadingPlace(
        item_id=row.id,
        title=row.title,
        page=row.page,
        page_count=row.page_count,
        read_at=row.read_at,
    )


async def record(
    session: AsyncSession,
    viewer_id: uuid.UUID,
    kind: library.FileKind,
    file_id: uuid.UUID,
    *,
    page: int,
    read_at: datetime,
    now: datetime,
) -> Position:
    """Store that the student was on `page` at `read_at`, unless they have been somewhere
    since, and that they read it now; answer with the place stored after the write.

    `page` must be one of the file's pages where their number is known (`library.require_page`).
    A `read_at` beyond `now` by more than `CLOCK_SKEW` is taken as `now`.
    """
    file = await library.own_file(session, viewer_id, kind, file_id)
    library.require_page(file, page)
    believed = now if read_at > now + CLOCK_SKEW else read_at
    statement = pg_insert(ReadingPosition).values(
        user_id=viewer_id, document_id=file.id, page=page, read_at=believed
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[ReadingPosition.document_id, ReadingPosition.user_id],
            set_={
                "page": statement.excluded.page,
                "read_at": statement.excluded.read_at,
                "updated_at": func.now(),
            },
            where=ReadingPosition.read_at < statement.excluded.read_at,
        )
    )
    seen = pg_insert(PageRead).values(
        user_id=viewer_id, document_id=file.id, page=page, read_at=now
    )
    await session.execute(
        seen.on_conflict_do_update(
            index_elements=[PageRead.document_id, PageRead.user_id, PageRead.page],
            set_={"read_at": seen.excluded.read_at},
        )
    )
    return await _stored(session, viewer_id, file.id)


class PagesRead:
    """`retention.streak.PagesRead`, as `workspace` fills it (§17.2, D3(a)): the different pages a
    student read in a window, across every one of their files. A page read again later is counted
    where it was last read."""

    async def between(
        self, session: AsyncSession, user_id: uuid.UUID, *, since: datetime, until: datetime
    ) -> int:
        read = await session.scalar(
            select(func.count())
            .select_from(PageRead)
            .where(PageRead.user_id == user_id, PageRead.read_at >= since, PageRead.read_at < until)
        )
        return int(read or 0)


__all__ = [
    "CLOCK_SKEW",
    "NOWHERE",
    "PagesRead",
    "Position",
    "ReadingPlace",
    "position",
    "record",
    "unfinished",
]
