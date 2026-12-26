"""Emailing every account before a change (§17.6): never late, never twice, never half-said."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from eulen.accounts.account_email import Delivery
from eulen.accounts.email_layout import DesignedMessage
from eulen.accounts.models import Language, User
from eulen.data.engine import Database
from eulen.retention import notices
from eulen.retention.models import AccountNotice, AccountNoticeDelivery
from eulen.retention.notices import Kind, Notice, NoticeRefusedError, Report, announce, told_by_hand

FAR = datetime.now(UTC).date() + timedelta(days=60)


def _notice(**changed: Any) -> Notice:
    stated: dict[str, Any] = {
        "key": "terms-next",
        "kind": "terms",
        "effective_on": FAR.isoformat(),
        "subject": {"en": "The Terms are changing", "ar": "ستتغيّر الشروط"},
        "body": {"en": ["Section 9 {now} says more."], "ar": ["أصبح القسم ٩ أوضح."]},
    }
    return Notice.model_validate_json(json.dumps(stated | changed))


class Outbox:
    """A mailer that keeps what it was given and answers as a test tells it to."""

    def __init__(self, *, configured: bool = True) -> None:
        self.is_configured = configured
        self.answers: list[Delivery] = []
        self.always = Delivery.SENT
        self.sent: list[DesignedMessage] = []
        self.bad: set[str] = set()
        """Addresses the provider never takes."""
        self.meanwhile: Callable[[], Awaitable[None]] | None = None
        """What happens while an email is being sent."""

    async def send_designed(self, message: DesignedMessage, *, timeout: float) -> Delivery:
        del timeout
        self.sent.append(message)
        if self.meanwhile is not None:
            await self.meanwhile()
        if message.to in self.bad:
            return Delivery.REFUSED
        return self.answers.pop(0) if self.answers else self.always

    @property
    def addresses(self) -> list[str]:
        return [message.to for message in self.sent]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    async def at_once(_seconds: float) -> None:
        return None

    monkeypatch.setattr(notices, "sleep", at_once)


@pytest.fixture
async def people(database: Database) -> dict[str, uuid.UUID]:
    """One reader of each language, one suspended, and two who are not told."""
    now = datetime.now(UTC)
    rows = {
        "en": User(email="en@example.com", preferred_language=Language.EN),
        "ar": User(email="ar@example.com", preferred_language=Language.AR),
        "suspended": User(
            email="suspended@example.com", preferred_language=Language.EN, suspended_at=now
        ),
        "closed": User(email="closed@example.com", preferred_language=Language.EN, closed_at=now),
        "deleted": User(email="gone@example.com", preferred_language=Language.EN, deleted_at=now),
    }
    async with database.session() as session:
        session.add_all(rows.values())
        await session.flush()
        return {name: row.id for name, row in rows.items()}


async def _send(database: Database, outbox: Outbox, notice: Notice | None = None) -> Report:
    return await announce(
        database,
        outbox,
        notice or _notice(),
        operator="ops@eulen",
        evidence="decision 12",
        dry_run=False,
    )


async def _deliveries(database: Database) -> list[AccountNoticeDelivery]:
    async with database.session() as session:
        rows = await session.scalars(select(AccountNoticeDelivery))
        return list(rows.all())


TOLD = {"en@example.com", "ar@example.com", "suspended@example.com"}


async def test_each_account_in_use_is_told_once_in_its_own_language(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox()

    first = await _send(database, outbox)
    second = await _send(database, outbox)

    assert (first.sent, first.complete) == (3, True)
    assert (second.sent, second.already_sent, second.complete) == (0, 3, True)
    assert sorted(outbox.addresses) == sorted(TOLD)
    arabic = next(message for message in outbox.sent if message.to == "ar@example.com")
    english = next(message for message in outbox.sent if message.to == "en@example.com")
    assert "أصبح القسم ٩ أوضح." in arabic.text
    assert "Section 9 {now} says more." in english.text
    assert "delete your account before then" in english.text
    assert all(row.sent_at is not None for row in await _deliveries(database))


async def test_a_dry_run_counts_and_writes_and_sends_nothing(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox(configured=False)

    report = await announce(
        database, outbox, _notice(), operator="ops@eulen", evidence="decision 12"
    )

    assert report.recipients == {"en": 2, "ar": 1}
    assert outbox.sent == []
    async with database.session() as session:
        assert (await session.scalars(select(AccountNotice))).all() == []


async def test_a_run_that_stops_is_continued_and_nobody_is_told_twice(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    """The provider goes down after the first email, and answers again on the next run."""
    outbox = Outbox()
    outbox.answers = [Delivery.SENT]
    outbox.always = Delivery.UNAVAILABLE
    stopped = await _send(database, outbox)
    assert (stopped.sent, stopped.complete) == (1, False)
    assert stopped.stopped is not None

    lost = outbox.sent[-1]
    outbox.sent.clear()
    outbox.always = Delivery.SENT
    continued = await _send(database, outbox)

    assert (continued.sent, continued.already_sent, continued.complete) == (2, 1, True)
    again = next(message for message in outbox.sent if message.to == lost.to)
    assert again.idempotency_key == lost.idempotency_key


async def test_a_lost_answer_is_not_repeated_once_the_provider_has_forgotten_it(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox()
    outbox.always = Delivery.UNAVAILABLE
    await _send(database, outbox)
    (attempt,) = await _deliveries(database)
    async with database.session() as session:
        await session.execute(
            update(AccountNoticeDelivery).values(attempted_at=datetime.now(UTC) - timedelta(days=2))
        )
    outbox.sent.clear()
    outbox.always = Delivery.SENT

    report = await _send(database, outbox)

    assert report.uncertain == [attempt.user_id]
    assert (report.sent, report.complete) == (2, False)
    assert len(outbox.sent) == 2


async def test_a_refused_address_is_reported_and_the_others_are_told(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox()
    outbox.answers = [Delivery.REFUSED]

    report = await _send(database, outbox)
    assert (report.sent, len(report.refused), report.left) == (2, 1, 1)
    assert not report.complete

    again = await _send(database, outbox)
    assert (again.sent, again.left, again.complete) == (1, 0, True)


async def test_whoever_joins_while_it_runs_is_told_too(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    """Wherever their id falls: here before everybody already told."""
    outbox = Outbox()

    async def join() -> None:
        if len(outbox.sent) == 3:
            async with database.session() as session:
                session.add(User(id=uuid.UUID(int=1), email="new@example.com"))

    outbox.meanwhile = join

    report = await _send(database, outbox)

    assert (report.sent, report.left, report.complete) == (4, 0, True)
    assert outbox.addresses[-1] == "new@example.com"


async def test_refused_addresses_do_not_keep_a_later_run_from_the_others(
    database: Database, people: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five in a row end a run. Tried first again, they would end every run after it."""
    monkeypatch.setattr(notices, "REFUSED_IN_A_ROW", 2)
    outbox = Outbox()
    outbox.bad = {"bad-1@example.com", "bad-2@example.com"}
    async with database.session() as session:
        session.add_all(
            User(id=uuid.UUID(int=number), email=f"bad-{number}@example.com") for number in (1, 2)
        )

    first = await _send(database, outbox)
    second = await _send(database, outbox)

    assert (first.sent, first.left) == (0, 5)
    assert first.stopped is not None
    assert (second.sent, second.left) == (3, 2)
    assert set(outbox.addresses[2:5]) == TOLD


@pytest.mark.parametrize("answers", [[Delivery.UNAVAILABLE, Delivery.REFUSED], None])
async def test_a_refusal_after_a_lost_answer_is_uncertain(
    database: Database, people: dict[str, uuid.UUID], answers: list[Delivery] | None
) -> None:
    """The lost one may have gone. In one run, or in the next, where the person's new address under
    the same key is refused because the first email went."""
    outbox = Outbox()
    if answers is None:
        outbox.always = Delivery.UNAVAILABLE
        await _send(database, outbox)
        outbox.always = Delivery.SENT
        outbox.answers = [Delivery.REFUSED]
    else:
        outbox.answers = answers

    report = await _send(database, outbox)

    assert report.refused == []
    assert len(report.uncertain) == 1
    assert (report.sent, report.left, report.complete) == (2, 1, False)
    (kept,) = [row for row in await _deliveries(database) if row.sent_at is None]
    assert kept.attempted_at is not None


async def test_somebody_told_by_hand_is_recorded_and_the_notice_can_finish(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox()
    outbox.bad = {"en@example.com"}
    await _send(database, outbox)

    async def by_hand(account: uuid.UUID, *, dry_run: bool) -> notices.ByHand:
        return await told_by_hand(
            database,
            _notice(),
            [account],
            operator="ops@eulen",
            evidence="ticket T-9",
            dry_run=dry_run,
        )

    shown = await by_hand(people["en"], dry_run=True)
    assert (shown.recorded, shown.left) == ((people["en"],), 1)
    done = await by_hand(people["en"], dry_run=False)
    assert (done.recorded, done.unknown, done.left) == ((people["en"],), (), 0)
    again = await by_hand(people["en"], dry_run=False)
    assert (again.recorded, again.unknown) == ((), (people["en"],))

    (row,) = [row for row in await _deliveries(database) if row.by_hand_operator is not None]
    assert (row.user_id, row.by_hand_operator, row.by_hand_evidence) == (
        people["en"],
        "ops@eulen",
        "ticket T-9",
    )
    outbox.sent.clear()
    assert (await _send(database, outbox)).complete
    assert outbox.sent == []


async def test_only_an_account_already_tried_can_be_recorded_as_told_by_hand(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    async def by_hand(account: uuid.UUID) -> notices.ByHand:
        return await told_by_hand(
            database,
            _notice(),
            [account],
            operator="ops@eulen",
            evidence="ticket T-9",
            dry_run=False,
        )

    with pytest.raises(NoticeRefusedError, match="not been sent"):
        await by_hand(people["en"])
    await _send(database, Outbox())
    async with database.session() as session:
        late = User(email="late@example.com")
        session.add(late)
        await session.flush()
        joined = late.id

    for account in (joined, people["closed"], uuid.uuid4()):
        assert (await by_hand(account)).unknown == (account,)


@pytest.mark.parametrize("extra", [["--told", str(uuid.uuid4()), "--send"], ["--record"]])
def test_recording_by_hand_is_kept_apart_from_sending(extra: list[str]) -> None:
    with pytest.raises(SystemExit):
        notices._arguments(["--operator", "a", "--evidence", "b", "--notice", "n.json", *extra])


async def test_refusals_in_a_row_stop_the_run(
    database: Database, people: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notices, "REFUSED_IN_A_ROW", 2)
    outbox = Outbox()
    outbox.always = Delivery.REFUSED

    report = await _send(database, outbox)

    assert len(outbox.sent) == 2
    assert report.stopped is not None
    assert [row.attempted_at for row in await _deliveries(database)] == [None, None]


async def test_a_rate_limit_is_waited_out(database: Database, people: dict[str, uuid.UUID]) -> None:
    outbox = Outbox()
    outbox.answers = [Delivery.RATE_LIMITED, Delivery.RATE_LIMITED]

    assert (await _send(database, outbox)).sent == 3


async def test_the_same_key_cannot_say_something_else(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    await _send(database, Outbox())
    outbox = Outbox()

    with pytest.raises(NoticeRefusedError, match="already been used"):
        await _send(database, outbox, _notice(subject={"en": "Other words", "ar": "كلمات أخرى"}))

    assert outbox.sent == []


async def test_less_than_thirty_days_is_refused(
    database: Database, people: dict[str, uuid.UUID]
) -> None:
    outbox = Outbox()
    soon = _notice(effective_on=(datetime.now(UTC).date() + timedelta(days=29)).isoformat())

    with pytest.raises(NoticeRefusedError, match="less than 30 days"):
        await _send(database, outbox, soon)

    assert outbox.sent == []


def test_the_thirty_days_are_whole_and_counted_to_the_day_in_jordan() -> None:
    notice = _notice(effective_on="2027-03-01")
    starts = datetime(2027, 2, 28, 21, tzinfo=UTC)

    assert notice.in_time(starts - timedelta(days=30))
    assert not notice.in_time(starts - timedelta(days=30) + timedelta(seconds=1))


async def test_a_deployment_without_email_is_told_so_before_anything_is_written(
    database: Database,
) -> None:
    with pytest.raises(NoticeRefusedError, match="no mail provider"):
        await _send(database, Outbox(configured=False))


@pytest.mark.parametrize("kind", list(Kind))
@pytest.mark.parametrize("language", list(Language))
def test_every_kind_says_when_and_what_can_be_done(kind: Kind, language: Language) -> None:
    notice = _notice(kind=kind.value, effective_on="2027-03-01")

    text = notices.email(notice, language).text

    assert ("1 March 2027" if language is Language.EN else "مارس") in text
    assert ("cancel" if language is Language.EN else "لغ") in text
    assert "support@eulen.ai" in text


@pytest.mark.parametrize(
    "changed",
    [
        {"subject": {"en": "Only English"}},
        {"body": {"en": ["Only English"], "ar": []}},
        {"subject": {"en": "Two\nlines", "ar": "سطر"}},
        {"kind": "advert"},
        {"key": "Not A Key"},
        {"extra": 1},
    ],
)
def test_a_notice_that_is_not_whole_is_refused(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _notice(**changed)


def test_a_file_that_cannot_be_read_says_so(tmp_path: Path) -> None:
    with pytest.raises(NoticeRefusedError, match="could not be read"):
        notices.read(tmp_path / "missing.json")
    (tmp_path / "half.json").write_text('{"key": "terms-next"}', encoding="utf-8")
    with pytest.raises(NoticeRefusedError, match="not complete"):
        notices.read(tmp_path / "half.json")


def test_the_dry_run_prints_the_email_in_both_languages() -> None:
    report = Report(dry_run=True, recipients={"en": 1}, already_sent=0, left=1)

    shown = json.loads(notices.printed(_notice(), report))

    assert set(shown["emails"]) == {"en", "ar"}
    assert shown["to_tell"] == {"en": 1}
    assert shown["complete"] is False
    assert date.fromisoformat(shown["effective_on"]) == FAR
