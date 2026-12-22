"""A Council session's lifecycle — resumed from the calls already made, cancelled, and ended
once (F5, F6 of the agentic-boundary audit, and the defects of the same code the audit listed:
siblings left running after a failure, a "ready" notice for a failed session, an unstable order).

The same doubles as `test_run_lifecycle`: real Postgres, the real ledger and lease, a scripted
provider.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import Attribution, CreditLedgerEntry, LedgerLine, LedgerStatus
from eulen.accounts.models import Role, User
from eulen.agent import council, trail
from eulen.agent.models import CouncilSession, CouncilStage, CouncilStatus, CouncilTake
from eulen.chat.streaming import EventKind
from eulen.data.engine import Database
from eulen.inference import audience
from eulen.inference.client import ProviderError
from eulen.inference.reasoning import effort_for
from eulen.services import skills as skill_library
from eulen.services.models import Notification, NotificationCategory
from tests.conftest import become
from tests.eulen.agent.harness import Fail, Say, World, build_world

TAKE = "council_take"
REVIEW = "council_review"
SYNTHESIS = "council_synthesis"
SELECTION = Purpose.SKILL_SELECTION.value
QUESTION = "Is dark matter a particle?"


@pytest.fixture
async def world(database: Database, database_settings: AppSettings) -> World:
    return await build_world(database, database_settings)


def _collaborators(world: World) -> council.RunCollaborators:
    return council.RunCollaborators(
        database=world.database,
        client=world.client,  # type: ignore[arg-type]
        structured=world.structured,  # type: ignore[arg-type]
        admission=world.admission,  # type: ignore[arg-type]
        credit_service=world.credits,
        stream=world.stream,  # type: ignore[arg-type]
        activity=world.activity,  # type: ignore[arg-type]
        notifier=world.notifier,  # type: ignore[arg-type]
        settings=world.settings,
    )


async def _start(world: World, *, skills: tuple[str, ...] = ()) -> uuid.UUID:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        row = await council.start(
            session,
            user=user,
            subscription=world.subscription(),
            thread_id=world.thread_id,
            question=QUESTION,
            credit_service=world.credits,
            client=world.client,  # type: ignore[arg-type]
            skills=skill_library.checked(skills),
        )
        return row.id


async def _row(world: World, session_id: uuid.UUID) -> CouncilSession:
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        session.expunge(row)
        return row


async def _takes(world: World, session_id: uuid.UUID) -> list[CouncilTake]:
    async with world.database.session() as session:
        found = await session.execute(
            select(CouncilTake)
            .where(CouncilTake.session_id == session_id)
            .order_by(CouncilTake.stage, CouncilTake.position)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _lines(world: World, row: CouncilSession) -> list[LedgerLine]:
    async with world.database.session() as session:
        found = await session.execute(
            select(LedgerLine).where(LedgerLine.reservation_id == row.reservation_id)
        )
        rows = list(found.scalars().all())
        session.expunge_all()
        return rows


async def _entry(world: World, row: CouncilSession) -> CreditLedgerEntry:
    async with world.database.session() as session:
        found = await session.execute(
            select(CreditLedgerEntry).where(CreditLedgerEntry.reservation_id == row.reservation_id)
        )
        entry = found.scalar_one()
        session.expunge(entry)
        return entry


def _script(world: World) -> int:
    count = world.settings.council_panelist_count
    world.client.say(TAKE, *(Say(f"take {i}") for i in range(count)))
    world.client.say(REVIEW, Say("a review"))
    world.client.say(SYNTHESIS, Say("The considered answer."))
    return count


async def test_a_session_completes_stores_every_call_in_order_and_notifies_once(
    world: World,
) -> None:
    count = _script(world)
    session_id = await _start(world)

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "completed"
    row = await _row(world, session_id)
    assert row.status is CouncilStatus.COMPLETED and row.finished_at is not None
    assert row.lease_token is None
    stored = await _takes(world, session_id)
    # A stable order the client can rely on: stage, then panelist.
    assert [(take.stage, take.position) for take in stored] == (
        [(CouncilStage.TAKE, i) for i in range(count)]
        + [(CouncilStage.REVIEW, i) for i in range(count)]
        + [(CouncilStage.SYNTHESIS, 0)]
    )
    assert stored[-1].content == "The considered answer." and stored[-1].agent_role is None
    # Each review lists every take but the reviewer's own.
    reviews = world.client.calls(REVIEW)
    assert len(reviews) == count
    for review in reviews:
        text = review.messages[-1].content
        assert sum(f"take {i}" in text for i in range(count)) == count - 1
    lines = await _lines(world, row)
    entry = await _entry(world, row)
    # Every take, every review, the synthesis — and the one skill selection made before the
    # first take, because the student left the citation-style category free (§15.6).
    assert len(lines) == 2 * count + 2
    assert len(world.client.calls(SELECTION)) == 1
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == sum(line.credits for line in lines)
    assert [raised["category"] for raised in world.notifier.raised] == [
        NotificationCategory.COUNCIL_READY
    ]
    # The deliberation shows on its own stream as a trail, then its delivered answer, then `done`
    # naming the answer's message (`test_council_trail` pins each part).
    kinds = world.stream.kinds(str(session_id))
    assert kinds[-2:] == [EventKind.DELTA.value, EventKind.DONE.value]
    assert set(kinds[:-2]) == {EventKind.COUNCIL_TRAIL.value}
    assert row.message_id is not None
    assert world.stream.published[-1][1].data == {"message_id": str(row.message_id)}
    # Nothing rides the student's own channel any more: the trail replaced `council_stage`.
    assert world.notifications.published == []


async def test_every_call_is_told_who_a_private_question_is_from(world: World) -> None:
    """The panel answers a lecturer as a lecturer (§8.3.1), and is told no name."""
    _script(world)
    await become(world.database, world.user.id, Role.LECTURER)

    outcome = await council.execute(await _start(world), _collaborators(world))

    assert outcome.status == "completed"
    for call in (*world.client.calls(TAKE), *world.client.calls(SYNTHESIS)):
        told = "\n".join(message.content for message in call.messages if message.content)
        assert audience.STANCES[Role.LECTURER] in told
        assert audience.STANCES[Role.STUDENT] not in told


async def test_a_crash_after_commit_preserves_the_council_notice_without_duplicate_rows(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _script(world)
    session_id = await _start(world)

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(world.notifier, "deliver", crash)
    with pytest.raises(asyncio.CancelledError):
        await council.execute(session_id, _collaborators(world))
    assert (await _row(world, session_id)).status is CouncilStatus.COMPLETED
    assert (await council.execute(session_id, _collaborators(world))).status == "terminal"
    async with world.database.session() as session:
        found = await session.execute(
            select(Notification).where(Notification.user_id == world.user.id)
        )
        [notice] = found.scalars().all()
    assert notice.category is NotificationCategory.COUNCIL_READY
    row = await _row(world, session_id)
    assert notice.payload == {
        "council_session_id": str(session_id),
        "message_id": str(row.message_id),
    }


async def test_a_failure_cancels_the_other_calls_instead_of_leaving_them_running(
    world: World,
) -> None:
    """With `asyncio.gather`, a failed take left its siblings calling the provider after the
    session had been released — spend recorded nowhere. A task group cancels them.

    **Ordered by events, not by sleeps.** The failing call fails once the first answer is stored,
    and the others wait for that failure and would finish shortly after it if nothing cancelled
    them. A fixed 50 ms head start for the first answer lost that race on a loaded runner (main's
    gate, run 41137840112): its storage was still in flight when the failure landed, so the task
    group cancelled it too and nothing was stored."""
    count = world.settings.council_panelist_count
    started: list[uuid.UUID] = []
    failing = asyncio.Event()

    async def after_the_first_answer_is_stored() -> None:
        for _ in range(500):
            if await _takes(world, started[0]):
                failing.set()
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the first take was never stored")

    async def finishing_after_the_failure() -> None:
        await failing.wait()
        await asyncio.sleep(0.2)

    world.client.say(
        TAKE,
        Say("take 0"),
        Fail(before=after_the_first_answer_is_stored),
        *(Say(f"take {i}", before=finishing_after_the_failure) for i in range(2, count)),
    )
    session_id = await _start(world)
    started.append(session_id)

    with pytest.raises(ProviderError):
        await council.execute(session_id, _collaborators(world), final_attempt=False)

    # Only the call that finished before the failure is stored and on the ledger. Which
    # panelist index that is is not fixed: the script is answered in the order the provider is
    # called, and `_take` awaits `guard.check()` — a database round trip — before it calls, so
    # the first-created task is not reliably the first to arrive. That the stored answer is the
    # one the script gave is what the test is about.
    row = await _row(world, session_id)
    assert [(t.stage, t.content) for t in await _takes(world, session_id)] == [
        (CouncilStage.TAKE, "take 0")
    ]
    assert len(await _lines(world, row)) == 2  # the selection, then the one stored take
    assert row.status is CouncilStatus.RUNNING and row.lease_token is None
    # Give the cancelled calls the time they would have needed (0.2 s after the failure):
    # nothing more appears.
    await asyncio.sleep(0.6)
    assert len(await _lines(world, row)) == 2  # the selection, then the one stored take


async def test_a_retried_session_makes_only_the_calls_it_still_owes(world: World) -> None:
    count = world.settings.council_panelist_count

    async def slow() -> None:
        await asyncio.sleep(0.5)

    world.client.say(REVIEW, Say("a review"))
    world.client.say(SYNTHESIS, Say("The considered answer."))
    session_id = await _start(world)
    collaborators = _collaborators(world)

    async def once_a_take_is_stored() -> None:
        # Not a fixed delay: the first answer is metered and stored after it arrives, and on a
        # loaded database that took longer than any short sleep, so the failure cancelled its
        # write too and left the retry nothing to skip (1 run in 5 locally).
        for _ in range(500):
            if await _takes(world, session_id):
                return
            await asyncio.sleep(0.01)

    # The second answer fails once a take is stored; the rest are slow enough for the failure
    # to cancel them.
    world.client.say(
        TAKE,
        Say("take 0"),
        Fail(before=once_a_take_is_stored),
        *(Say(f"take {i}", before=slow) for i in range(2, count)),
    )
    with pytest.raises(ProviderError):
        await council.execute(session_id, collaborators, final_attempt=False)
    stored_first = len(await _takes(world, session_id))
    answered_first = len(world.client.calls(TAKE)) - 1  # the failed one answered nothing
    assert 1 <= stored_first <= answered_first

    outcome = await council.execute(session_id, collaborators, final_attempt=False)

    assert outcome.status == "completed"
    stored = await _takes(world, session_id)
    assert len(stored) == 2 * count + 1
    # No panelist's take was asked for twice once it was stored.
    answered_takes = len(world.client.calls(TAKE)) - 1
    assert answered_takes == count + (answered_first - stored_first)
    row = await _row(world, session_id)
    entry = await _entry(world, row)
    lines = await _lines(world, row)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == sum(line.credits for line in lines)


async def test_the_last_attempt_failing_releases_the_hold_and_does_not_say_the_session_is_ready(
    world: World,
) -> None:
    """The audit's finding: a failed, refunded session raised "Your Council session is ready"."""
    world.client.say(TAKE, *(Say(f"take {i}") for i in range(4)))
    world.client.say(REVIEW, Fail())
    session_id = await _start(world)

    with pytest.raises(ProviderError):
        await council.execute(session_id, _collaborators(world), final_attempt=True)

    row = await _row(world, session_id)
    assert row.status is CouncilStatus.FAILED
    entry = await _entry(world, row)
    assert entry.status is LedgerStatus.RELEASED and entry.charged_credits == 0
    assert all(line.attribution is Attribution.PLATFORM for line in await _lines(world, row))
    assert world.notifier.raised == []
    assert world.stream.kinds(str(session_id))[-1] == EventKind.ERROR.value
    assert row.message_id is None


async def test_a_cancel_stops_before_the_next_call_and_charges_for_what_was_done(
    world: World,
) -> None:
    async def cancel() -> None:
        async with world.database.session() as session:
            row = await session.get(CouncilSession, session_id, with_for_update=True)
            assert row is not None
            await council.request_cancel(world.credits, session, row, world.subscription())

    count = _script(world)
    world.client.script[REVIEW] = [Say("a review", before=cancel)]
    session_id = await _start(world)

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "cancelled"
    row = await _row(world, session_id)
    assert row.status is CouncilStatus.CANCELLED and row.finished_at is not None
    # The takes were stored; the reviews that were in flight finished and are stored too, and
    # the synthesis was never asked for.
    assert world.client.calls(SYNTHESIS) == []
    assert all(take.stage is not CouncilStage.SYNTHESIS for take in await _takes(world, session_id))
    entry = await _entry(world, row)
    lines = await _lines(world, row)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == sum(line.credits for line in lines)
    assert len(lines) >= count
    assert world.notifier.raised == []
    assert world.stream.kinds(str(session_id))[-1] == EventKind.STOPPED.value
    assert row.message_id is None


async def test_a_cancel_with_no_executor_alive_closes_the_session_here(world: World) -> None:
    session_id = await _start(world)
    held = (await _entry(world, await _row(world, session_id))).held_credits
    before = world.buckets.credits_of(world.user.id)

    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id, with_for_update=True)
        assert row is not None
        closed = await council.request_cancel(world.credits, session, row, world.subscription())

    assert closed is True
    row = await _row(world, session_id)
    assert row.status is CouncilStatus.CANCELLED
    assert (await _entry(world, row)).status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before + held
    # And a worker arriving later finds nothing to do.
    assert (await council.execute(session_id, _collaborators(world))).status == "terminal"
    assert world.client.requests == []


async def test_a_session_runs_at_the_setting_its_hold_was_sized_for(world: World) -> None:
    """The audit's finding: the executor read the student's dial when it ran, so a dial raised
    while the session waited made calls the hold had not been sized for."""
    _script(world)
    session_id = await _start(world)
    stored = (await _row(world, session_id)).reasoning_effort
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        user.council_reasoning_default = "max"

    await council.execute(session_id, _collaborators(world))

    deliberation = {
        request.effort for request in world.client.requests if request.purpose.value != SELECTION
    }
    assert deliberation == {stored}
    # The skill selection is sized and sent at the internal level, whatever the dial (§15.5).
    levels = world.client.levels
    [selection] = world.client.calls(SELECTION)
    assert selection.effort == effort_for(Purpose.SKILL_SELECTION, levels.internal, levels)


async def test_a_session_another_executor_holds_is_left_to_it(world: World) -> None:
    session_id = await _start(world)
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.status = CouncilStatus.RUNNING
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = datetime.now(UTC).replace(year=datetime.now(UTC).year + 1)

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "leased" and outcome.retry_after is not None
    assert world.client.requests == []


async def test_a_session_whose_hold_is_closed_is_failed_not_run_unpaid(world: World) -> None:
    session_id = await _start(world)
    row = await _row(world, session_id)
    async with world.database.session() as session:
        entry = (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == row.reservation_id
                )
            )
        ).scalar_one()
        entry.status = LedgerStatus.RELEASED

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "failed" and world.client.requests == []
    assert (await _row(world, session_id)).status is CouncilStatus.FAILED


def _keep(_: Any) -> None: ...


# ---------------------------------------------------------- endings the route never sees ---


async def test_a_session_cancelled_while_no_worker_held_it_is_closed_by_the_next_one(
    world: World,
) -> None:
    session_id = await _start(world)
    held = (await _entry(world, await _row(world, session_id))).held_credits
    before = world.buckets.credits_of(world.user.id)
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.cancel_requested_at = datetime.now(UTC)  # recorded while a worker held it, then died

    assert (await council.execute(session_id, _collaborators(world))).status == "cancelled"

    assert (await _row(world, session_id)).status is CouncilStatus.CANCELLED
    assert world.client.requests == []
    assert world.buckets.credits_of(world.user.id) == before + held
    assert world.stream.kinds(str(session_id)) == [EventKind.STOPPED.value]


async def test_a_cancel_that_lands_during_the_synthesis_wins_over_the_delivery(
    world: World,
) -> None:
    async def cancel() -> None:
        async with world.database.session() as session:
            row = await session.get(CouncilSession, session_id, with_for_update=True)
            assert row is not None
            await council.request_cancel(world.credits, session, row, world.subscription())

    _script(world)
    world.client.script[SYNTHESIS] = [Say("The considered answer.", before=cancel)]
    session_id = await _start(world)

    assert (await council.execute(session_id, _collaborators(world))).status == "cancelled"

    row = await _row(world, session_id)
    assert row.status is CouncilStatus.CANCELLED
    entry = await _entry(world, row)
    assert entry.status is LedgerStatus.SETTLED
    assert entry.charged_credits == sum(line.credits for line in await _lines(world, row))
    assert world.notifier.raised == []


async def test_a_cancel_of_a_finished_session_changes_nothing(world: World) -> None:
    _script(world)
    session_id = await _start(world)
    assert (await council.execute(session_id, _collaborators(world))).status == "completed"

    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id, with_for_update=True)
        assert row is not None
        closed = await council.request_cancel(world.credits, session, row, world.subscription())

    assert closed is False
    row = await _row(world, session_id)
    assert row.status is CouncilStatus.COMPLETED and row.cancel_requested_at is None


async def test_a_session_that_outlives_its_hold_is_failed_and_its_hold_returned(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow() -> None:
        await asyncio.sleep(5)

    count = world.settings.council_panelist_count
    world.client.say(TAKE, *(Say(f"take {i}", before=slow) for i in range(count)))
    session_id = await _start(world)
    held = (await _entry(world, await _row(world, session_id))).held_credits
    before = world.buckets.credits_of(world.user.id)
    monkeypatch.setattr(world.credits, "seconds_left", lambda reservation, at: 0.2)

    assert (await council.execute(session_id, _collaborators(world))).status == "failed"

    row = await _row(world, session_id)
    assert row.status is CouncilStatus.FAILED
    assert (await _entry(world, row)).status is LedgerStatus.RELEASED
    assert world.buckets.credits_of(world.user.id) == before + held
    assert world.notifier.raised == []


class _Unreachable:
    def __init__(self) -> None:
        self.attempted = 0

    async def publish(self, key: str, event: Any) -> Any:
        self.attempted += 1
        raise ConnectionError("the stream is unreachable")

    async def publish_many(self, key: str, events: Any) -> Any:
        return await self.publish(key, events)


async def test_a_session_whose_stream_and_push_are_down_still_completes_and_is_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def undeliverable(row: Notification, *, at: datetime) -> None:
        raise ConnectionError("push is unreachable")

    _script(world)
    session_id = await _start(world)
    collaborators = _collaborators(world)
    stream = _Unreachable()
    activity = _Unreachable()
    collaborators.stream = stream  # type: ignore[assignment]
    collaborators.activity = activity  # type: ignore[assignment]
    monkeypatch.setattr(world.notifier, "deliver", undeliverable)
    monkeypatch.setattr(trail, "PUBLISH_BACKOFF_SECONDS", 0)

    assert (await council.execute(session_id, collaborators)).status == "completed"

    row = await _row(world, session_id)
    assert row.status is CouncilStatus.COMPLETED and row.message_id is not None
    # Every stream event is a courtesy the deliberation does not depend on: an unreachable
    # stream costs the student the events, never their answer (§7.5's delivery is after the
    # commit that decided it, and its failure is not the session's).
    assert stream.attempted >= 1
    async with world.database.session() as session:
        found = await session.execute(
            select(Notification).where(Notification.user_id == world.user.id)
        )
        [notice] = found.scalars().all()
    assert notice.category is NotificationCategory.COUNCIL_READY


# ------------------------------------------------------------------------------ skills ---


def _questions(world: World) -> list[str]:
    """The shared question every take, review and synthesis was sent — the last message before
    each call's own trailing one."""
    return [
        request.messages[-2].content
        for purpose in (TAKE, REVIEW, SYNTHESIS)
        for request in world.client.calls(purpose)
    ]


async def test_a_students_skill_shapes_every_call_and_leaves_nothing_to_select(
    world: World,
) -> None:
    """A skill the student chose is folded into the question every call rereads (§15.2), and with
    the only category filled there is nothing for a selection call to add, so none is made."""
    _script(world)
    session_id = await _start(world, skills=("apa",))

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "completed"
    assert world.client.calls(SELECTION) == []
    folded = skill_library.fold((skill_library.get("apa"),), QUESTION)
    questions = _questions(world)
    assert questions and all(question == folded for question in questions)
    row = await _row(world, session_id)
    assert row.skills == ["apa"]
    assert row.applied_skills == ["apa"]


async def test_eulens_pick_for_a_free_category_is_made_once_and_kept_across_a_resume(
    world: World,
) -> None:
    """The selection runs before the first take and is stored, so a session that fails part-way
    and is resumed follows the skill its first takes followed — and pays for the choice once."""
    count = world.settings.council_panelist_count
    world.client.say(SELECTION, Say('{"skills": ["harvard"]}'))
    world.client.say(TAKE, Say("take 0"), Fail(), *(Say(f"take {i}") for i in range(2, count)))
    world.client.say(REVIEW, Say("a review"))
    world.client.say(SYNTHESIS, Say("The considered answer."))
    session_id = await _start(world)

    with pytest.raises(ProviderError):
        await council.execute(session_id, _collaborators(world), final_attempt=False)
    assert (await _row(world, session_id)).applied_skills == ["harvard"]

    outcome = await council.execute(session_id, _collaborators(world), final_attempt=False)

    assert outcome.status == "completed"
    assert len(world.client.calls(SELECTION)) == 1
    body = skill_library.get("harvard").body
    assert all(question.startswith(body) for question in _questions(world))


async def test_a_selection_the_provider_cannot_answer_leaves_the_session_to_run_without_one(
    world: World,
) -> None:
    _script(world)
    world.client.say(SELECTION, Fail())
    session_id = await _start(world)

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "completed"
    assert (await _row(world, session_id)).applied_skills == []
    assert all(question == QUESTION for question in _questions(world))
