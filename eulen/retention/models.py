"""Announcements, and which account closed which (`components/Announcement.md`, D28); and the
notices emailed to every account before a change, with who was sent each (`notices.py`).

**An announcement is a short notice an operator publishes to every account** — a tip, or a change
worth knowing — that stays in the student's view until they close it. Its words are authored in
both languages at once (§22.1), so there is no state in which a notice exists in one and not the
other, and the database holds the pair together rather than trusting the authoring path alone.

**The identifier is the announcement's identity, and its words never change under it.** There is
no edit: a notice whose meaning changes is a new announcement with a new id, which is what makes
"closed" mean "closed for good" — a dismissal is never quietly reopened by a rewrite, and a
rewrite that must be seen again is seen again because it is a different row. Withdrawing one
stops it being shown; the row and its history stay, because a dismissal names it.

**A dismissal is one row per account and announcement, and nothing else.** The primary key is the
pair, so a second close — the same student on a second device, two tabs at once, a retried
request — finds the row already there rather than writing another (`announcements.dismiss`). It
is never expired and never reopened by the server (D28): what the student closed stays closed on
every device and in every session.

**Owned here, read nowhere else.** `retention` is the only block that reads these tables;
`analytics`' account export receives the dismissals through `retention.account_rows`, the same
contribution `agent`, `workspace` and `billing` make (D6(a)), and the announcements themselves are
platform content rather than any account's record (`account_export.OUT_OF_SCOPE`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UserScopedMixin


class Announcement(Base):
    """One notice, in both languages, as an operator published it.

    `created_at` is when it was published and began to show. A platform table: it names no
    account, so it carries no `user_id` (`data.base.UserScopedMixin`'s "visible decision").
    """

    __tablename__ = "announcements"
    __table_args__ = (
        # Both languages or neither: a description that exists in one language only is the
        # one-language string §22.1 forbids, written into the database instead of the code.
        CheckConstraint("(body_en IS NULL) = (body_ar IS NULL)", name="body_in_both_languages"),
        # A withdrawal records who did it and why, as every operator act does (§19.6).
        CheckConstraint(
            "(withdrawn_at IS NULL) = (withdrawn_by IS NULL) "
            "AND (withdrawn_at IS NULL) = (withdrawal_evidence IS NULL)",
            name="withdrawal_recorded_whole",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    """The stable identifier a dismissal is keyed by. Issued here, never by the operator."""

    title_en: Mapped[str] = mapped_column(nullable=False)
    title_ar: Mapped[str] = mapped_column(nullable=False)
    body_en: Mapped[str | None] = mapped_column(default=None)
    body_ar: Mapped[str | None] = mapped_column(default=None)
    """The optional line or two beneath the title, in both languages or in neither."""

    published_by: Mapped[str] = mapped_column(nullable=False)
    """The operator who published it, as their tooling names them."""

    publication_evidence: Mapped[str] = mapped_column(nullable=False)
    """Why: the decision or ticket the notice answers."""

    withdrawn_at: Mapped[datetime | None] = mapped_column(default=None)
    """When it stopped showing, or null while it shows. Never cleared: a withdrawn notice that
    must show again is published again, under a new id."""

    withdrawn_by: Mapped[str | None] = mapped_column(default=None)
    withdrawal_evidence: Mapped[str | None] = mapped_column(default=None)


class AnnouncementDismissal(Base, UserScopedMixin):
    """One account's closing of one announcement (D28). `created_at` is when it was first closed.

    Keyed by the pair, so it exists at most once however many times, and from however many
    devices, the student closes the same notice.
    """

    __tablename__ = "announcement_dismissals"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "announcement_id", name="pk_announcement_dismissals"),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_announcement_dismissals_user_id_users"
        ),
        ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name="fk_announcement_dismissals_announcement_id_announcements",
        ),
    )

    announcement_id: Mapped[uuid.UUID] = mapped_column(nullable=False)


class AccountNotice(Base):
    """One email to every account that something is about to change (`retention.notices`).

    A platform table: it names no account. Its words never change once it is recorded, which is what
    lets a later run continue it.
    """

    __tablename__ = "account_notices"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    key: Mapped[str] = mapped_column(nullable=False, unique=True)
    """The operator's name for it, which makes two runs the same notice."""

    kind: Mapped[str] = mapped_column(nullable=False)
    """One of `notices.Kind`."""

    effective_on: Mapped[date] = mapped_column(nullable=False)
    subject_en: Mapped[str] = mapped_column(nullable=False)
    subject_ar: Mapped[str] = mapped_column(nullable=False)
    body_en: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    body_ar: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False)
    """Its paragraphs, without the closing sentence its kind adds."""

    operator: Mapped[str] = mapped_column(nullable=False)
    evidence: Mapped[str] = mapped_column(nullable=False)


class AccountNoticeDelivery(Base, UserScopedMixin):
    """One account being sent one notice: the proof it was told, and why it is not told twice.

    In the account's export, and erased with it.
    """

    __tablename__ = "account_notice_deliveries"
    __table_args__ = (
        PrimaryKeyConstraint("notice_id", "user_id", name="pk_account_notice_deliveries"),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_account_notice_deliveries_user_id_users"
        ),
        ForeignKeyConstraint(
            ["notice_id"],
            ["account_notices.id"],
            name="fk_account_notice_deliveries_notice_id_account_notices",
        ),
    )

    notice_id: Mapped[uuid.UUID] = mapped_column(nullable=False)

    attempted_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the email that may have gone was first attempted, written before the attempt. Null where
    the provider certainly sent nothing."""

    sent_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the email was accepted for delivery, or null while that is not known."""

    refused_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the provider last refused it. The next attempt comes after everyone else's."""

    by_hand_operator: Mapped[str | None] = mapped_column(Text(), default=None)
    by_hand_evidence: Mapped[str | None] = mapped_column(Text(), default=None)
    """Who recorded that a person was told by hand, and the proof. `sent_at` is then the time of the
    record. Null where the command sent it."""


__all__ = [
    "AccountNotice",
    "AccountNoticeDelivery",
    "Announcement",
    "AnnouncementDismissal",
]
