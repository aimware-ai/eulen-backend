"""§4.2's `notifications` and `recaps`, plus the daily roll §17.2 computes a streak from.

**Why these rows are on the platform tier** (`EULEN_MODULAR_MONOLITH.md` §3.4, D1(b), B4).
The notification row and its preferences are written by `retention` and read by `agent`,
`analytics` and `billing`, which is why the tier exists at all: left in `retention`, every
other block imported *upward* into it. The daily roll and the recap row go with them for the
same reason once an edge is counted rather than a table — `analytics`' account export reads
all four tables to answer "what does Eulen hold about this student" (§25), so keeping those
two behind `retention` would keep the export's upward import. The *behaviour* stays where it
belongs: the Dashboard, the streak and the recap generator are `eulen.retention`'s (§17), and
they read these rows downward like every other block.

**The category enum is closed, and what it does not contain is load-bearing.** §17.4:
"No notification category exists purely to drive re-engagement. Every one maps to
something genuinely true happening. This is enforced by the category enum being closed
and reviewed, not by convention." And §17.2 is more specific still: a broken streak is
stated plainly if the student looks for it and is **never pushed as a loss-aversion
notification** — "the backend emits no notification on streak break — that is enforced by
the notification category enum simply not containing one." There is no
`streak_broken` member below, and its absence is the mechanism rather than a comment
about one.

**The model is transport-agnostic** (§32.56). A notification is a durable row with a
category and a payload; *how* it reaches a student is a separate `channel`. MVP is web —
in-app over §7.5's SSE stream, plus email for the categories a student has enabled for
email — and Stage 2/3 native push adds a deliverer and a `NotificationChannel` member,
not a schema migration and not a second notifications table.

**Preferences are stored as exceptions, not as a full matrix.** §17.4 makes notifications
"rare and factual by default, each category independently toggleable", so the default is
on and a row exists only where a student has turned something off. Keying it on
`(user_id, category, channel)` is what keeps the transport-agnostic claim honest: adding
push adds rows people can write, not a column.

**A recap is a row only when there was something to report** (§17.3). "If a week had
nothing genuinely worth reporting, no recap generates for it. Silence is the default; a
result is the exception. The generator returns `None` and no notification fires — there is
no hollow 'quiet week!' path in the code." A missing `(user_id, week_start)` row therefore
means exactly that, and nothing in this schema can represent an empty recap.

**The daily roll is in Postgres, not in Tinybird** (§4.5, §17.2). §17.2 specifies "a
per-user daily activity roll, incremented on the first qualifying turn of each local
day", and §17.1 has the Dashboard read pre-materialised rollups — this is that rollup for
the streak widget. It is not in the analytics sink because Tinybird is an append-only
event store that is never the system of record (§4.5, §4.4's rule applied one layer
across), and because a streak is a *product* fact a student is shown, not telemetry.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.models import Language
from eulen.data.base import Base, UserScopedMixin, native_enum


class NotificationCategory(StrEnum):
    """§17.4's closed category vocabulary. Seven members, and no eighth.

    Each maps to something genuinely true happening, which is the standing test for
    whether a member belongs here at all. Adding one is a product decision reviewed
    against that sentence, not a convenience — and the enum being native to Postgres
    means adding one is also a migration, which is the right amount of friction for a
    decision about what may interrupt a student.
    """

    STREAK_MILESTONE = "streak_milestone"
    """A streak reached a milestone (§17.2, §17.4).

    A milestone is an achievement that happened. **There is deliberately no counterpart
    for a broken streak** — see this module's docstring, and §17.2.
    """

    AGENT_TASK_RESULT = "agent_task_result"
    """A scheduled task produced a result, or reported a degraded state (§14.3, §17.4).

    Includes the honest failure state: §14.3 requires a monitoring task that cannot find
    its target to surface a degraded state rather than "nothing new", and a state nobody
    is told about is not surfaced.
    """

    COUNCIL_READY = "council_ready"
    """A Council session finished its synthesis (§13, §17.4)."""

    WEEKLY_RECAP = "weekly_recap"
    """A recap generated — which, per §17.3, only happens in a week with something real
    to report."""

    STUDY_REMINDER = "study_reminder"
    """The time the student chose to be reminded to study has come (founder decision, 2026-12-23,
    §32.142).

    The one member that reports no event of Eulen's: what is true is that the student asked for
    it, at this time. So it exists only while `users.study_reminder_time` is set, it is never
    turned on for anybody, and it says nothing about a streak."""

    USAGE_WINDOW = "usage_window"
    """A usage window is approaching exhaustion, or has reset (§18.8, §17.4).

    **Disclosed ahead of the block, never after.** §18.8 exists because the single
    sharpest complaint in this product category is an undisclosed mid-task cliff
    (`EULEN_COMPETITIVE_LANDSCAPE.md`), and a warning that arrives after the wall is the
    same failure in a politer form.
    """

    BILLING = "billing"
    """A billing event a student needs to know about (§19, §17.4). Always humor-free."""


class NotificationChannel(StrEnum):
    """How a notification reaches a student (§32.56).

    Two at MVP because MVP is web-only. Native push is a Stage 2/3 concern and adds a
    member plus a deliverer — the point of the model being transport-agnostic is that it
    adds nothing else.
    """

    IN_APP = "in_app"
    """§7.5's single authenticated SSE stream, plus the in-app list.

    Switching a category off on this channel keeps it out of both: no stream event, and no
    entry in `GET /v1/notifications` waiting to interrupt later, which would be the same
    interruption arriving by a slower route. **It decides nothing about email**, which is
    §17.4's "independently toggleable": a category still on for email is still recorded —
    the row email is delivered from and `emailed_at` is kept on — marked `in_app = false`
    so no in-app surface shows it. Only a category off on every channel records nothing
    (§32.56).
    """

    EMAIL = "email"
    """Transactional mail, for the categories a student has enabled for it (§17.4,
    §32.15)."""


class Notification(Base, UserScopedMixin):
    """§4.2's `notifications`: one durable, factual thing that happened.

    Durable rather than transient because §17.4 requires a student who was offline to see
    it on return — an SSE-only notification is one that a closed laptop deletes.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_notifications_user_id_users"),
        Index("ix_notifications_user_id_created_at", "user_id", "created_at"),
        # Only the rows a badge counts: unread and shown in-app. The unread count, the
        # `unread_only` page and "mark read through" each read exactly this set for one
        # student, so their cost follows what is unread rather than everything ever received
        # (`services.notifications.unread_count`).
        Index(
            "ix_notifications_user_id_unread",
            "user_id",
            "created_at",
            "id",
            postgresql_where=text("read_at IS NULL AND in_app IS TRUE"),
        ),
        UniqueConstraint("user_id", "category", "occurrence"),
        # Nulls are distinct in a unique constraint, so this binds exactly the notifications
        # that name their occurrence and leaves every other one unconstrained — the same
        # reasoning as `due_work`'s `(kind, reference)`.
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    category: Mapped[NotificationCategory] = mapped_column(
        native_enum(NotificationCategory, "notification_category"), nullable=False
    )

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    """The facts the client renders from — a streak length, a task id, a reset instant.

    **Facts, never prose.** The authored bilingual copy lives in `retention/copy.py` and
    is resolved by `users.preferred_language` (§22.1); a stored sentence would freeze one
    language into the row and would make a copy revision a data migration.
    """

    read_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the student marked it read, or null. What `PATCH /v1/notifications/{id}`
    sets."""

    in_app: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    """Whether the student had this category on in-app when it was recorded (§17.4).

    False for a notification recorded only to be emailed: it exists so the email has a
    durable row to be delivered from and recorded on, and no in-app surface — the list, the
    unread count, the stream — ever shows it. Fixed at recording, because whether a student
    was told in-app is a fact about that moment; turning the category on later does not
    retroactively deliver what they had switched off.
    """

    occurrence: Mapped[str | None] = mapped_column(default=None)
    """What makes this notification the one for a single real event, or null.

    Unique with `(user_id, category)`, so a notification raised for the same occurrence again
    — a retried job, a second turn on the same day, two workers at once — is refused by the
    database rather than delivered twice. A streak milestone names the streak's first day and
    the rung it reached (`retention.jobs.record_activity`), and a usage-window notice its place
    in its pool's descent (`analytics.jobs._disclose_windows`); a category whose rows are
    already unique by other means leaves it null.
    """

    emailed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the email deliverer sent this one, or null where it did not (§32.56).

    On the row rather than in a separate delivery table, because at MVP there is exactly
    one channel that can fail independently of the row existing. A third channel that
    needs its own outcome is what would justify a table, and it does not exist yet.
    """


class NotificationPreference(Base, UserScopedMixin):
    """One category a student has switched off on one channel (§17.4).

    **A row means "off".** The default is on, so an account that has never touched its
    settings has no rows here at all — which is also what makes the default cheap: the
    common case is an empty result, not six rows per student per channel.
    """

    __tablename__ = "notification_preferences"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_notification_preferences_user_id_users"
        ),
        UniqueConstraint("user_id", "category", "channel"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    category: Mapped[NotificationCategory] = mapped_column(
        native_enum(NotificationCategory, "notification_category"), nullable=False
    )
    channel: Mapped[NotificationChannel] = mapped_column(
        native_enum(NotificationChannel, "notification_channel"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    """Whether this category reaches this student on this channel.

    The column exists although a row only ever means "off" today: a student who turns
    something off and back on writes `true` here rather than deleting the row, which keeps
    "I have made a choice about this" distinguishable from "I have never looked".
    """


class DailyActivity(Base, UserScopedMixin):
    """§17.2's per-user daily activity roll — the streak's only source of truth.

    **The day is the student's local day, not a UTC day** (§17.2). "A day boundary
    computed in UTC would break a streak for a student studying at 1am local time, which
    would be a fabricated loss." The local date is computed where the row is written,
    from `users.timezone`, and stored — so a student who later changes timezone does not
    retroactively rewrite which days they studied on.

    **A row exists only for a day with a qualifying turn, a card review or enough pages read.**
    A streak is therefore a question about consecutive present rows, and an absent row is an
    unambiguous "nothing substantive happened", which is the honest thing to say.
    """

    __tablename__ = "daily_activity"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_daily_activity_user_id_users"),
        PrimaryKeyConstraint("user_id", "local_day", name="pk_daily_activity"),
    )

    local_day: Mapped[date] = mapped_column(Date, nullable=False)
    """The student's own calendar day, in their profile timezone (§17.2)."""

    turns: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    """Qualifying turns on that day — a message sent **and answered** (§17.2).

    Not app opens and not idle sessions. The count beyond the first is not what a streak
    reads; it is what the recap's "what your week looked like" is assembled from (§17.3),
    which is the reason the roll counts rather than merely existing.
    """

    cards_reviewed: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    """Cards answered in saved reviews on that day (§16.3, founder decision of 2026-12-22). Kept
    apart from `turns`, so neither writer touches the other's count and the recap can say each."""

    pages_read: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    """Pages of the student's own files read on that day, where there were enough for the day to
    count (`retention.streak.READING_PAGES`), and zero below that. Kept apart for
    `cards_reviewed`'s reason."""

    timezone: Mapped[str | None] = mapped_column(default=None)
    """The timezone `local_day` was computed in, or null where the account had none.

    Recorded so a day is interpretable after the fact. A null means the row fell back to
    UTC because the student had set no timezone — which §17.2 accepts as the fallback, and
    which is worth being able to see rather than guess at when a streak looks wrong.
    """


class Recap(Base, UserScopedMixin):
    """§4.2's `recaps`: one week's summary, and only for a week that had one (§17.3).

    **Unique on `(user_id, week_start)`**, which is what makes generation idempotent under
    §24.3's at-least-once execution: a retried job for the same week cannot produce a
    second recap or a second notification.
    """

    __tablename__ = "recaps"
    __table_args__ = (
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_recaps_user_id_users"),
        UniqueConstraint("user_id", "week_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    week_start: Mapped[date] = mapped_column(Date, nullable=False)
    """The Monday of the seven days this recap summarises (§17.3).

    A fixed weekly cadence, not a rolling per-user timer: §17.3 generates "once a week, at
    the start of the week, summarizing the seven days prior", so the window is the same
    for everybody and the row is keyed by it.
    """

    facts: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    """What actually happened, as structured facts (§17.3).

    Every item in a recap "must be something that actually happened", and keeping the
    facts beside the phrasing is what makes that checkable after the fact: the numbers a
    student is shown can be compared against the rows they were derived from without
    re-running the generator.
    """

    summary: Mapped[str] = mapped_column(nullable=False)
    """The one phrased paragraph (§17.3).

    §17.3 allows "at most one model call to phrase the recap", and that call has no
    triggering turn — so it is platform cost, §18.9 Group A, and is recorded as such. The
    phrasing never introduces a fact the `facts` column does not contain.
    """

    language: Mapped[Language | None] = mapped_column(
        native_enum(Language, "user_language"), nullable=True
    )
    """The language `summary` is written in: the account's `preferred_language` when the recap
    was phrased (§22.1, `retention.jobs`).

    Stored, because the account's language can change after the week is written, and a client
    must mark the paragraph's own language and direction rather than assume the interface's.
    Null only for a recap phrased before the column existed (migration 0077), whose language
    was not recorded and is not guessed."""


__all__ = [
    "DailyActivity",
    "Notification",
    "NotificationCategory",
    "NotificationChannel",
    "NotificationPreference",
    "Recap",
]
