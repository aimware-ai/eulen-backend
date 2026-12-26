"""Emailing every account that a price, the Terms or Eulen itself is about to change (§17.6).

    python -m eulen.retention.notices --operator NAME --evidence TEXT --notice FILE
    python -m eulen.retention.notices --operator NAME --evidence TEXT --notice FILE --send

The Terms (7.1, 14.2, 15.3, 17.1) promise an email at least 30 days before such a change. This
sends it, to each person in their own language.

**Without `--send` it is a dry run**: it checks the notice, counts who would get it, prints the
email in both languages, and writes and sends nothing.

**The notice is a file**, so that it is reviewed before it is run::

    {
      "key": "terms-2027-03",
      "kind": "terms",
      "effective_on": "2027-03-01",
      "subject": {"en": "...", "ar": "..."},
      "body": {"en": ["a paragraph", "another"], "ar": ["...", "..."]}
    }

`kind` is `price`, `terms` or `service`, and adds the sentence that says when the change applies and
what a person who does not accept it can do. The body says what changes.

**Never twice, and it can be stopped and run again.** Each account's delivery is recorded before its
email is attempted and marked when it is accepted. A second run of the same `key` continues where
the first stopped; the same `key` with other words is refused. An attempt whose answer was lost is
repeated under the same idempotency key, which the mail provider honors for a day. After that nobody
can say whether it arrived, so it is reported (`uncertain`) and left to a person.

**Never late.** An email that would leave less than 30 days is not sent, on any run.

**Who gets it**: every account not deleted and not closed, a suspended one included, because its
plan goes on. An account created while the notice is going out gets it too.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final
from zoneinfo import ZoneInfo

import httpx2
from babel.dates import format_date
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from config import get_settings
from eulen.accounts.account_email import AccountMailer, Delivery
from eulen.accounts.copy import LocalisedText, in_arabic_digits
from eulen.accounts.email_layout import (
    APP_ICON,
    DesignedMessage,
    Email,
    Isolated,
    Rendered,
    Sentence,
    render,
)
from eulen.accounts.models import Language, User
from eulen.data.engine import Database
from eulen.observability import configure_observability
from eulen.retention.models import AccountNotice, AccountNoticeDelivery
from eulen.services.mail import build_mailer

logger = logging.getLogger(__name__)

NOTICE_PERIOD: Final = timedelta(days=30)
"""What the Terms promise, counted to the start of the day the change takes effect."""

JORDAN: Final = ZoneInfo("Asia/Amman")
"""Where that day starts: the Terms are made under Jordan's law."""

SAFE_TO_REPEAT: Final = timedelta(hours=23)
"""How long after its first attempt an email may be attempted again. The mail provider remembers an
idempotency key for 24 hours."""

SEND_TIMEOUT_SECONDS: Final = 10.0
ATTEMPTS: Final = 5
REFUSED_IN_A_ROW: Final = 5
"""After this many refusals and no success between them, the fault is not one address."""

BATCH: Final = 200
SUPPORT: Final = "support@eulen.ai"

sleep = asyncio.sleep


class Kind(StrEnum):
    """What is changing. Stored as text (`AccountNotice.kind`)."""

    PRICE = "price"
    TERMS = "terms"
    SERVICE = "service"


# ------------------------------------------------------------------------------ the words ---

CLOSING: Final[dict[Kind, LocalisedText]] = {
    Kind.PRICE: LocalisedText(
        en=(
            "If you have a paid plan, the new price applies from your first renewal on or after "
            "{date}, never to a period you've already paid for. If you don't accept it, cancel "
            "before that renewal and you won't be charged it."
        ),
        ar=(
            "إن كانت لديك خطة مدفوعة، فسيُطبَّق السعر الجديد من أول تجديد لها في {date} أو بعده، "
            "ولن يُطبَّق على فترة سبق أن دفعت ثمنها. وإذا كنت لا تقبله، فألغِ خطتك قبل ذلك التجديد "
            "ولن تُحاسَب عليه."
        ),
    ),
    Kind.TERMS: LocalisedText(
        en=(
            "This takes effect on {date}. If you don't accept it, you can cancel your plan and "
            "close your account before then. If you go on using Eulen after that, the new version "
            "applies to you."
        ),
        ar=(
            "يسري ذلك من {date}. وإذا كنت لا تقبله، فيمكنك إلغاء خطتك وإغلاق حسابك قبل هذا "
            "التاريخ. وإذا واصلت استخدام Eulen بعده، فستسري عليك النسخة الجديدة."
        ),
    ),
    Kind.SERVICE: LocalisedText(
        en=(
            "This takes effect on {date}. If you don't accept it, you can cancel your plan before "
            "then."
        ),
        ar="يسري ذلك من {date}. وإذا كنت لا تقبله، فيمكنك إلغاء خطتك قبل هذا التاريخ.",
    ),
}
"""What the Terms say happens next (7.1, 14.2, 17), so that no notice can leave it out."""

FOOTER: Final = LocalisedText(
    en="You're getting this because you have an Eulen account. Questions? Write to {support}.",
    ar="تصلك هذه الرسالة لأن لديك حسابًا في Eulen. إذا كان لديك سؤال، فاكتب إلى {support}.",
)

Line = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\r\n]+$"),
]
Paragraph = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Paragraphs = Annotated[tuple[Paragraph, ...], Field(min_length=1, max_length=10)]


class Subject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: Line
    ar: Line


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: Paragraphs
    ar: Paragraphs


class Notice(BaseModel):
    """One notice, as its file states it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{2,63}$")]
    """What makes it one notice across runs."""

    kind: Kind
    effective_on: date
    subject: Subject
    body: Body

    def in_time(self, now: datetime) -> bool:
        """Whether somebody told at `now` still has the whole notice period."""
        takes_effect = datetime.combine(self.effective_on, time.min, JORDAN)
        return takes_effect - now >= NOTICE_PERIOD


def _as_written(words: str) -> Sentence:
    """An operator's words, in which a brace is a brace and not a placeholder."""
    return Sentence(words.replace("{", "{{").replace("}", "}}"))


def _day(day: date, language: Language) -> str:
    written = format_date(day, format="d MMMM y", locale=language.value)
    return in_arabic_digits(written) if language is Language.AR else written


def email(notice: Notice, language: Language) -> Rendered:
    """The notice as one language's readers get it."""
    subject = notice.subject.ar if language is Language.AR else notice.subject.en
    body = notice.body.ar if language is Language.AR else notice.body.en
    closing = Sentence(
        CLOSING[notice.kind].resolve(language), {"date": _day(notice.effective_on, language)}
    )
    return render(
        Email(
            subject=subject,
            heading=_as_written(subject),
            paragraphs=(*(_as_written(paragraph) for paragraph in body), closing),
            footer=Sentence(FOOTER.resolve(language), {"support": Isolated(SUPPORT, "ltr")}),
        ),
        language,
    )


# ------------------------------------------------------------------------------- the run ---


class NoticeRefusedError(ValueError):
    """The notice cannot be sent as it is. Nothing was written or sent."""


@dataclass(slots=True)
class Report:
    """What one run did. Accounts are named by their ids alone."""

    dry_run: bool
    recipients: dict[str, int]
    """Accounts to be told, by language, before this run."""

    already_sent: int
    sent: int = 0
    refused: list[uuid.UUID] = field(default_factory=list)
    """The mail provider would not take these. Nothing went; the next run tries them again."""

    uncertain: list[uuid.UUID] = field(default_factory=list)
    """Attempted over a day ago with the answer lost. Never sent again: write to them by hand."""

    stopped: str | None = None
    """Why the run ended before everybody was tried."""

    @property
    def complete(self) -> bool:
        return self.stopped is None and not self.refused and not self.uncertain


def _values(notice: Notice) -> dict[str, Any]:
    return {
        "key": notice.key,
        "kind": notice.kind.value,
        "effective_on": notice.effective_on,
        "subject_en": notice.subject.en,
        "subject_ar": notice.subject.ar,
        "body_en": list(notice.body.en),
        "body_ar": list(notice.body.ar),
    }


async def _recorded(database: Database, notice: Notice) -> AccountNotice | None:
    """The notice an earlier run recorded under this key, which must say the same thing."""
    async with database.session() as session:
        row = await session.scalar(select(AccountNotice).where(AccountNotice.key == notice.key))
        if row is None:
            return None
        if any(getattr(row, name) != value for name, value in _values(notice).items()):
            raise NoticeRefusedError(
                f"{notice.key!r} has already been used for a notice that says something else. "
                "Give a new notice a new key."
            )
        session.expunge(row)
        return row


def _waiting(notice_id: uuid.UUID | None) -> Any:
    """Who is still to be told."""
    waiting = select(User).where(User.deleted_at.is_(None), User.closed_at.is_(None))
    if notice_id is None:
        return waiting
    told = select(AccountNoticeDelivery.user_id).where(
        AccountNoticeDelivery.notice_id == notice_id, AccountNoticeDelivery.sent_at.is_not(None)
    )
    return waiting.where(User.id.not_in(told))


async def _claim(
    database: Database, notice_id: uuid.UUID, user_id: uuid.UUID, now: datetime
) -> tuple[bool, datetime]:
    """Record the attempt before it is made. Whether it is the first, and when that was."""
    async with database.session() as session:
        first = await session.scalar(
            insert(AccountNoticeDelivery)
            .values(notice_id=notice_id, user_id=user_id, attempted_at=now)
            .on_conflict_do_nothing()
            .returning(AccountNoticeDelivery.attempted_at)
        )
        if first is not None:
            return True, first
        earlier = await session.get_one(AccountNoticeDelivery, (notice_id, user_id))
        return False, earlier.attempted_at


async def _settle(
    database: Database, notice_id: uuid.UUID, user_id: uuid.UUID, sent_at: datetime | None
) -> None:
    """Mark the attempt accepted, or forget it where the provider certainly sent nothing."""
    async with database.session() as session:
        attempt = await session.get(AccountNoticeDelivery, (notice_id, user_id))
        if attempt is None:
            return
        if sent_at is None:
            await session.delete(attempt)
        else:
            attempt.sent_at = sent_at


async def _attempt(mailer: AccountMailer, message: DesignedMessage) -> tuple[Delivery, bool]:
    """Send one email, waiting out what passes. The outcome, and whether it may have gone anyway."""
    lost = False
    outcome = Delivery.UNAVAILABLE
    for tried in range(ATTEMPTS):
        if tried:
            await sleep(2 ** (tried - 1))
        outcome = await mailer.send_designed(message, timeout=SEND_TIMEOUT_SECONDS)
        if outcome not in (Delivery.RATE_LIMITED, Delivery.UNAVAILABLE):
            break
        lost = lost or outcome is Delivery.UNAVAILABLE
    return outcome, lost and outcome is not Delivery.SENT


async def announce(
    database: Database,
    mailer: AccountMailer,
    notice: Notice,
    *,
    operator: str,
    evidence: str,
    dry_run: bool = True,
) -> Report:
    """Tell every account that has not been told. See the module's own account of the rules."""
    if not operator.strip() or not evidence.strip():
        raise NoticeRefusedError("a notice names its operator and the decision it announces")
    if not notice.in_time(datetime.now(UTC)):
        raise NoticeRefusedError(
            f"{notice.effective_on} is less than {NOTICE_PERIOD.days} days away. The Terms promise "
            "that long; choose a later day."
        )
    if not dry_run and not mailer.is_configured:
        raise NoticeRefusedError("this deployment has no mail provider configured")
    emails = {language: email(notice, language) for language in Language}
    recorded = await _recorded(database, notice)
    if recorded is None and not dry_run:
        async with database.session() as session:
            await session.execute(
                insert(AccountNotice)
                .values(
                    id=uuid.uuid4(),
                    operator=operator.strip(),
                    evidence=evidence.strip(),
                    **_values(notice),
                )
                .on_conflict_do_nothing()
            )
        recorded = await _recorded(database, notice)
    notice_id = recorded.id if recorded is not None else None

    waiting = _waiting(notice_id).subquery()
    async with database.session() as session:
        counted = await session.execute(
            select(waiting.c.preferred_language, func.count()).group_by(
                waiting.c.preferred_language
            )
        )
        recipients = {language.value: count for language, count in counted.tuples()}
        told = await session.scalar(
            select(func.count())
            .select_from(AccountNoticeDelivery)
            .where(
                AccountNoticeDelivery.notice_id == notice_id,
                AccountNoticeDelivery.sent_at.is_not(None),
            )
        )
    report = Report(dry_run=dry_run, recipients=recipients, already_sent=told or 0)
    if dry_run or notice_id is None:
        return report

    after: uuid.UUID | None = None
    refused_in_a_row = 0
    while report.stopped is None:
        batch = _waiting(notice_id).order_by(User.id).limit(BATCH)
        if after is not None:
            batch = batch.where(User.id > after)
        async with database.session() as session:
            people = (await session.scalars(batch.with_only_columns(User.id))).all()
        if not people:
            break
        for person in people:
            after = person
            now = datetime.now(UTC)
            if not notice.in_time(now):
                report.stopped = "fewer than 30 days are left before the change"
                break
            # Read again here: an address, a language or the account itself may have changed since
            # the batch was listed.
            async with database.session() as session:
                user = await session.scalar(_waiting(notice_id).where(User.id == person))
            if user is None:
                continue
            first, attempted_at = await _claim(database, notice_id, person, now)
            if now - attempted_at > SAFE_TO_REPEAT:
                report.uncertain.append(person)
                continue
            rendered = emails[user.preferred_language]
            outcome, lost = await _attempt(
                mailer,
                DesignedMessage(
                    to=user.email,
                    subject=rendered.subject,
                    html=rendered.html,
                    text=rendered.text,
                    inline_images=(APP_ICON,),
                    idempotency_key=f"eulen-account-notice/{notice_id}/{person}",
                ),
            )
            if outcome is Delivery.SENT:
                await _settle(database, notice_id, person, datetime.now(UTC))
                report.sent += 1
                refused_in_a_row = 0
                continue
            if first and not lost:
                await _settle(database, notice_id, person, None)
            if outcome is not Delivery.REFUSED:
                report.stopped = f"the mail provider did not accept email ({outcome.value})"
                break
            report.refused.append(person)
            refused_in_a_row += 1
            if refused_in_a_row == REFUSED_IN_A_ROW:
                report.stopped = f"the mail provider refused {REFUSED_IN_A_ROW} emails in a row"
                break
    return report


# ---------------------------------------------------------------------------- the command ---


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m eulen.retention.notices",
        description="Email every account that a price, the Terms or Eulen is about to change.",
    )
    parser.add_argument("--operator", required=True, help="who is sending it")
    parser.add_argument("--evidence", required=True, help="the decision it announces")
    parser.add_argument("--notice", required=True, type=Path, help="the notice's JSON file")
    parser.add_argument(
        "--send",
        action="store_true",
        help="send it; without this, count and show, and send nothing",
    )
    return parser.parse_args(argv)


def read(path: Path) -> Notice:
    try:
        return Notice.model_validate_json(path.read_bytes())
    except OSError as error:
        raise NoticeRefusedError(f"the notice could not be read: {error}") from error
    except ValidationError as error:
        raise NoticeRefusedError(f"the notice is not complete:\n{error}") from error


async def run(arguments: argparse.Namespace, notice: Notice) -> Report:
    settings = get_settings()
    database = Database(settings)
    try:
        async with httpx2.AsyncClient() as http:
            return await announce(
                database,
                build_mailer(settings, http),
                notice,
                operator=arguments.operator,
                evidence=arguments.evidence,
                dry_run=not arguments.send,
            )
    finally:
        await database.dispose()


def printed(notice: Notice, report: Report) -> str:
    """What the operator reads, as JSON."""
    shown: dict[str, Any] = {
        "notice": notice.key,
        "effective_on": notice.effective_on.isoformat(),
        "dry_run": report.dry_run,
        "complete": report.complete,
        "to_tell": report.recipients,
        "already_sent": report.already_sent,
        "sent": report.sent,
        "refused": [str(account) for account in report.refused],
        "uncertain": [str(account) for account in report.uncertain],
        "stopped": report.stopped,
    }
    if report.dry_run:
        shown["emails"] = {
            language.value: {
                "subject": email(notice, language).subject,
                "text": email(notice, language).text,
            }
            for language in Language
        }
    return json.dumps(shown, ensure_ascii=False, indent=2)


def main(argv: Sequence[str] | None = None) -> None:
    configure_observability(get_settings())
    arguments = _arguments(argv)
    try:
        notice = read(arguments.notice)
        report = asyncio.run(run(arguments, notice))
    except NoticeRefusedError as error:
        raise SystemExit(str(error)) from error
    logger.info(
        "Account notice run finished",
        extra={
            "operator": arguments.operator,
            "account_notice": notice.key,
            "dry_run": report.dry_run,
            "notices_sent": report.sent,
            "notices_refused": len(report.refused),
            "notices_uncertain": len(report.uncertain),
            "stopped": report.stopped,
        },
    )
    # The preview is in two scripts, whatever the console's own encoding is.
    sys.stdout.buffer.write((printed(notice, report) + "\n").encode("utf-8"))
    sys.exit(0 if report.complete else 1)


__all__ = [
    "Kind",
    "Notice",
    "NoticeRefusedError",
    "Report",
    "announce",
    "email",
    "read",
]


if __name__ == "__main__":
    main()
