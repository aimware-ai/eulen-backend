"""A Council session's activity trail and its answer in the thread (`eulen/agent/council.py`,
`eulen/agent/council_trail.py`; founder, 2026-12-15), against real Postgres and the doubles in
`harness`.

What is pinned, each as the student would notice it broken:

- **The steps, in order, in the student's terms.** The perspectives convened, each one's take and
  review as it is kept, the moment the answer begins to be written; then the delivered answer as
  `delta`s ahead of `done`, which names the answer's message. Positions rise by one per step, and
  the stream and the stored trail say the same thing.
- **Nothing internal.** Every step carries exactly its kind's fields, and a sentence is shown only
  where it is the student's: never a marker, a word about the deliberation or a model, or a
  sentence in another language than the question's.
- **The answer is a message of the thread**, delivered in the transaction that completes the
  session, and never streamed before that commit.
- **A resumed session shows its work once**, whether it stopped among the takes or the reviews: the
  calls it reads back carry the steps they were kept with, and positions stay contiguous.
- **A Cancel ends the trail where the deliberation stopped**, and delivers nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.models import User
from eulen.agent import council, council_trail, trail
from eulen.agent.council_trail import CouncilTrailResponse
from eulen.agent.models import (
    CouncilSession,
    CouncilStage,
    CouncilStatus,
    CouncilTake,
    CouncilTrailItem,
)
from eulen.chat.models import Message, MessageRole, Thread
from eulen.chat.streaming import Event, EventKind
from eulen.data.engine import Database
from eulen.inference.client import ProviderError
from eulen.services import skills as skill_library
from tests.eulen.agent.harness import Fail, Say, World, build_world

TAKE = "council_take"
REVIEW = "council_review"
SYNTHESIS = "council_synthesis"
QUESTION = "Is dark matter a particle?"
CONCLUSION = "Dark matter is most likely a particle that has not yet been detected."
NOTE = "The particle account still explains the most evidence."
ANSWER = "Dark matter is most likely a particle, though the evidence is indirect. " * 20

FIELDS = {
    "convened": {"id", "seq", "kind", "perspective_id", "perspectives"},
    "take": {"id", "seq", "kind", "perspective_id", "conclusion"},
    "review": {"id", "seq", "kind", "perspective_id", "note"},
    "writing": {"id", "seq", "kind", "perspective_id"},
}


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


async def _start(world: World, question: str = QUESTION) -> uuid.UUID:
    async with world.database.session() as session:
        user = await session.get(User, world.user.id)
        assert user is not None
        row = await council.start(
            session,
            user=user,
            subscription=world.subscription(),
            thread_id=world.thread_id,
            question=question,
            credit_service=world.credits,
            client=world.client,  # type: ignore[arg-type]
            skills=skill_library.checked(("apa",)),
        )
        return row.id


def _take(index: int) -> str:
    return f"Take {index}: the rotation curves point to unseen mass.\n\nSummary: {CONCLUSION}"


def _script(world: World) -> int:
    count = world.settings.council_panelist_count
    world.client.say(TAKE, *(Say(_take(i)) for i in range(count)))
    world.client.say(REVIEW, Say(f"The others missed lensing.\n**Summary:** {NOTE}"))
    world.client.say(SYNTHESIS, Say(ANSWER))
    return count


async def _row(world: World, session_id: uuid.UUID) -> CouncilSession:
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        session.expunge(row)
        return row


async def _snapshot(world: World, session_id: uuid.UUID) -> CouncilTrailResponse:
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        return await council_trail.snapshot(session, row)


def _items(snapshot: CouncilTrailResponse) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in snapshot.items]


def _stream(world: World, session_id: uuid.UUID) -> list[Event]:
    return [event for key, event in world.stream.published if key == str(session_id)]


def _steps(events: list[Event]) -> list[dict[str, Any]]:
    return [dict(event.data) for event in events if event.kind is EventKind.COUNCIL_TRAIL]


def _follow(events: list[Event], snapshot: CouncilTrailResponse) -> list[dict[str, Any]]:
    """A client that read `snapshot` and then followed the stream from its beginning, by the
    rule `CouncilTrailResponse` gives it: ignore what it holds, apply the next position."""
    held = _items(snapshot)
    high = snapshot.last_seq
    for step in _steps(events):
        if step["seq"] <= high:
            continue
        assert step["seq"] == high + 1, "a gap: the client would read the trail again"
        held.append(step)
        high = step["seq"]
    return held


# ------------------------------------------------------------------ the whole trail ---


async def test_a_deliberation_shows_its_perspectives_takes_reviews_and_writing_in_order(
    world: World,
) -> None:
    count = _script(world)
    session_id = await _start(world)

    outcome = await council.execute(session_id, _collaborators(world))

    assert outcome.status == "completed"
    stored = _items(await _snapshot(world, session_id))
    events = _stream(world, session_id)
    # The stream carries exactly what is stored, in the same order, positions rising by one.
    assert _steps(events) == stored
    assert [step["seq"] for step in stored] == list(range(1, 2 * count + 3))
    kinds = [step["kind"] for step in stored]
    assert kinds == ["convened"] + ["take"] * count + ["review"] * count + ["writing"]
    assert stored[0]["perspectives"] == [
        {"id": str(index), "label": council.PANELIST_LABELS[index % 4]} for index in range(count)
    ]
    assert stored[0]["perspective_id"] is None and stored[-1]["perspective_id"] is None
    # Each perspective's take and review, once each, with the sentence it wrote for the student.
    for kind, field, sentence in (("take", "conclusion", CONCLUSION), ("review", "note", NOTE)):
        shown = [step for step in stored if step["kind"] == kind]
        assert sorted(step["perspective_id"] for step in shown) == [str(i) for i in range(count)]
        assert {step[field] for step in shown} == {sentence}
    # Nothing internal: every step carries exactly its kind's fields.
    for step in stored:
        assert set(step) == FIELDS[step["kind"]], step


async def test_the_sentence_is_cut_from_what_is_kept_and_what_the_others_read(
    world: World,
) -> None:
    """The closing line is the student's alone: the stored take, the reviews' prompt, the
    synthesis' prompt and the session's read never carry it."""
    _script(world)
    session_id = await _start(world)

    await council.execute(session_id, _collaborators(world))

    async with world.database.session() as session:
        found = await session.execute(
            select(CouncilTake).where(CouncilTake.session_id == session_id)
        )
        kept = {(take.stage, take.position): take.content for take in found.scalars().all()}
    # Takes are asked at once, so which panelist got which scripted answer is not fixed.
    count = world.settings.council_panelist_count
    assert {kept[(CouncilStage.TAKE, i)] for i in range(count)} == {
        f"Take {i}: the rotation curves point to unseen mass." for i in range(count)
    }
    assert {kept[(CouncilStage.REVIEW, i)] for i in range(count)} == {"The others missed lensing."}
    assert kept[(CouncilStage.SYNTHESIS, 0)] == ANSWER
    later = [*world.client.calls(REVIEW), *world.client.calls(SYNTHESIS)]
    assert later
    assert all(CONCLUSION not in request.messages[-1].content for request in later)
    assert all(
        NOTE not in request.messages[-1].content for request in world.client.calls(SYNTHESIS)
    )
    # Each take and review was asked for its closing line, after its own trailing instruction.
    assert all(
        request.messages[-1].content.endswith(council.CONCLUSION_INSTRUCTION)
        for request in world.client.calls(TAKE)
    )
    assert all(
        request.messages[-1].content.endswith(council.REVIEW_NOTE_INSTRUCTION)
        for request in world.client.calls(REVIEW)
    )
    # The shared prefix every take replays is unchanged: the instruction trails, never leads.
    prefixes = {tuple(request.messages[:-1]) for request in world.client.calls(TAKE)}
    assert len(prefixes) == 1


# --------------------------------------------------------------------- the answer ---


async def test_the_answer_is_delivered_into_the_thread_and_streams_after_it_is(
    world: World,
) -> None:
    _script(world)
    session_id = await _start(world)

    await council.execute(session_id, _collaborators(world))

    row = await _row(world, session_id)
    assert row.status is CouncilStatus.COMPLETED and row.message_id is not None
    async with world.database.session() as session:
        message = await session.get(Message, row.message_id)
        assert message is not None
        thread_messages = (
            (await session.execute(select(Message).where(Message.thread_id == world.thread_id)))
            .scalars()
            .all()
        )
    # One message in the thread — the answer — and none for the question.
    assert [found.id for found in thread_messages] == [message.id]
    assert message.thread_id == world.thread_id
    assert message.role is MessageRole.ASSISTANT
    assert message.author_user_id == world.user.id
    assert message.content == ANSWER
    assert message.skills == ["apa"]
    # Trail, then the answer's fragments, then `done` naming the message.
    events = _stream(world, session_id)
    kinds = [event.kind for event in events]
    deltas = [index for index, kind in enumerate(kinds) if kind is EventKind.DELTA]
    assert len(deltas) > 1
    last_step = max(i for i, kind in enumerate(kinds) if kind is EventKind.COUNCIL_TRAIL)
    assert last_step < deltas[0] and deltas == list(range(deltas[0], deltas[-1] + 1))
    assert kinds[deltas[-1] + 1 :] == [EventKind.DONE]
    assert "".join(str(events[i].data["text"]) for i in deltas) == ANSWER
    assert events[-1].data == {"message_id": str(message.id)}
    # Everyone watching the thread learns the answer is in it, and nothing of the deliberation.
    assert [(key, event.kind, event.data) for key, event in world.activity.published] == [
        (
            str(world.thread_id),
            EventKind.COUNCIL_PROGRESS,
            {"session_id": str(session_id), "status": "completed", "message_id": str(message.id)},
        )
    ]
    assert world.notifier.raised[0]["payload"] == {
        "council_session_id": str(session_id),
        "message_id": str(message.id),
    }


async def test_the_answer_is_never_streamed_before_its_delivery_commits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ending's transaction fails: nothing of the answer reached the stream, no message
    exists, and the session is left for the next executor to deliver."""
    _script(world)
    session_id = await _start(world)

    async def fail_the_ending(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("the database went away mid-commit")

    monkeypatch.setattr(world.credits, "settle", fail_the_ending)

    with pytest.raises(ConnectionError):
        await council.execute(session_id, _collaborators(world), final_attempt=False)

    assert EventKind.DELTA not in {event.kind for event in _stream(world, session_id)}
    row = await _row(world, session_id)
    assert row.status is CouncilStatus.RUNNING and row.message_id is None
    async with world.database.session() as session:
        assert (
            await session.execute(select(Message).where(Message.thread_id == world.thread_id))
        ).first() is None
    monkeypatch.undo()

    assert (await council.execute(session_id, _collaborators(world))).status == "completed"
    # The synthesis kept before the failure is the one delivered; it was not asked for twice.
    assert len(world.client.calls(SYNTHESIS)) == 1
    stored = _items(await _snapshot(world, session_id))
    assert [step["kind"] for step in stored].count("writing") == 1


# --------------------------------------------------------------------- resumption ---


async def test_a_session_resumed_among_its_takes_shows_each_take_once(world: World) -> None:
    count = world.settings.council_panelist_count
    session_id = await _start(world)

    async def once_a_take_is_stored() -> None:
        for _ in range(500):
            async with world.database.session() as session:
                if (
                    await session.execute(
                        select(CouncilTake).where(CouncilTake.session_id == session_id)
                    )
                ).first():
                    return
            await asyncio.sleep(0.01)

    async def slow() -> None:
        await asyncio.sleep(0.5)

    world.client.say(
        TAKE,
        Say(_take(0)),
        Fail(before=once_a_take_is_stored),
        *(Say(_take(i), before=slow) for i in range(2, count)),
    )
    world.client.say(REVIEW, Say(f"A review.\nSummary: {NOTE}"))
    world.client.say(SYNTHESIS, Say(ANSWER))

    with pytest.raises(ProviderError):
        await council.execute(session_id, _collaborators(world), final_attempt=False)
    before = await _snapshot(world, session_id)
    first, *kept = [step.kind for step in before.items]
    assert first == "convened" and kept == ["take"] * len(kept)
    assert 1 <= len(kept) < count

    world.client.script[TAKE] = [Say(_take(i)) for i in range(count)]
    assert (await council.execute(session_id, _collaborators(world))).status == "completed"

    after = await _snapshot(world, session_id)
    stored = _items(after)
    assert [step["seq"] for step in stored] == list(range(1, 2 * count + 3))
    assert [step["kind"] for step in stored].count("convened") == 1
    takes = [step["perspective_id"] for step in stored if step["kind"] == "take"]
    assert sorted(takes) == [str(i) for i in range(count)]
    # What was shown before the stop is still shown, unchanged, at the same positions.
    assert stored[: len(before.items)] == _items(before)
    # A client that read the trail before the stop and followed the stream from its start holds
    # exactly the stored trail.
    assert _follow(_stream(world, session_id), before) == stored


async def test_a_session_resumed_among_its_reviews_keeps_its_takes_and_their_steps(
    world: World,
) -> None:
    count = world.settings.council_panelist_count
    world.client.say(TAKE, *(Say(_take(i)) for i in range(count)))
    world.client.say(REVIEW, Fail())
    session_id = await _start(world)

    with pytest.raises(ProviderError):
        await council.execute(session_id, _collaborators(world), final_attempt=False)
    before = await _snapshot(world, session_id)
    assert [step.kind for step in before.items] == ["convened"] + ["take"] * count

    world.client.script[REVIEW] = [Say(f"A review.\nSummary: {NOTE}")]
    world.client.say(SYNTHESIS, Say(ANSWER))
    assert (await council.execute(session_id, _collaborators(world))).status == "completed"

    stored = _items(await _snapshot(world, session_id))
    assert len(world.client.calls(TAKE)) == count  # no take was asked for twice
    assert [step["kind"] for step in stored] == (
        ["convened"] + ["take"] * count + ["review"] * count + ["writing"]
    )
    assert [step["seq"] for step in stored] == list(range(1, 2 * count + 3))
    assert stored[: count + 1] == _items(before)
    assert _follow(_stream(world, session_id), before) == stored


async def test_an_executor_that_lost_its_session_shows_nothing_more(world: World) -> None:
    """Another executor takes the session mid-take: this one's take is refused before it is kept
    or shown, and the session is left exactly as its new executor holds it."""
    count = world.settings.council_panelist_count
    session_id = await _start(world)

    async def taken_over() -> None:
        async with world.database.session() as session:
            row = await session.get(CouncilSession, session_id, with_for_update=True)
            assert row is not None
            row.lease_token = uuid.uuid4()
            row.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)

    async def slow() -> None:
        await asyncio.sleep(0.5)

    # The others answer only after the takeover, so none of them can be kept before it.
    world.client.say(
        TAKE,
        Say(_take(0), before=taken_over),
        *(Say(_take(i), before=slow) for i in range(1, count)),
    )

    assert (await council.execute(session_id, _collaborators(world))).status == "lost"

    snapshot = await _snapshot(world, session_id)
    assert [step.kind for step in snapshot.items] == ["convened"]
    assert snapshot.last_seq == 1
    async with world.database.session() as session:
        kept = (
            await session.execute(select(CouncilTake).where(CouncilTake.session_id == session_id))
        ).all()
    assert kept == []


# ------------------------------------------------------------------- cancellation ---


async def test_a_cancelled_session_ends_its_trail_where_it_stopped(world: World) -> None:
    count = _script(world)

    async def cancel() -> None:
        async with world.database.session() as session:
            row = await session.get(CouncilSession, session_id, with_for_update=True)
            assert row is not None
            await council.request_cancel(world.credits, session, row, world.subscription())

    world.client.script[REVIEW] = [Say(f"A review.\nSummary: {NOTE}", before=cancel)]
    session_id = await _start(world)

    assert (await council.execute(session_id, _collaborators(world))).status == "cancelled"

    stored = _items(await _snapshot(world, session_id))
    kinds = [step["kind"] for step in stored]
    assert kinds[: count + 1] == ["convened"] + ["take"] * count
    assert "writing" not in kinds  # the answer was never begun
    assert [step["seq"] for step in stored] == list(range(1, len(stored) + 1))
    assert world.client.calls(SYNTHESIS) == []
    events = _stream(world, session_id)
    assert events[-1].kind is EventKind.STOPPED
    assert EventKind.DELTA not in {event.kind for event in events}
    assert (await _row(world, session_id)).message_id is None
    assert [event.data for _, event in world.activity.published] == [
        {"session_id": str(session_id), "status": "cancelled"}
    ]


# ------------------------------------------- a session the previous release opened ---


async def test_a_session_with_no_thread_is_given_one_of_its_own_when_it_starts(
    world: World,
) -> None:
    """Expand-only (migration 0088): the previous release may still open a session with no
    thread. It gets a thread of the student's own, titled with its question, and its answer."""
    _script(world)
    question = "  Is dark matter\n a particle — and what would settle it for good, " + "x" * 60
    session_id = await _start(world, question)
    async with world.database.session() as session:
        row = await session.get(CouncilSession, session_id)
        assert row is not None
        row.thread_id = None

    assert (await council.execute(session_id, _collaborators(world))).status == "completed"

    row = await _row(world, session_id)
    assert row.thread_id is not None and row.thread_id != world.thread_id
    async with world.database.session() as session:
        thread = await session.get(Thread, row.thread_id)
        message = await session.get(Message, row.message_id)
    assert thread is not None and message is not None
    assert thread.user_id == world.user.id and thread.title_generated is True
    assert thread.title is not None and len(thread.title) == 80 and thread.title.endswith("…")
    assert thread.title.startswith("Is dark matter a particle — and what")
    assert message.thread_id == thread.id and message.content == ANSWER


# --------------------------------------------------------------- the one sentence ---


@pytest.mark.parametrize(
    ("answered", "kept", "said"),
    [
        ("The answer.\nSummary: It holds.", "The answer.", "It holds."),
        ("The answer.\n\n**Summary:** It holds.\n\n", "The answer.", "It holds."),
        ("The answer.\nSummary:\nIt holds.", "The answer.", "It holds."),
        ("الجواب.\nالملخص: إنه صحيح.", "الجواب.", "إنه صحيح."),
        ("The answer.\nملخص: إنه صحيح.", "The answer.", "إنه صحيح."),
        (
            "A summary: the point.\nMore of the answer.",
            "A summary: the point.\nMore of the answer.",
            "",
        ),
        ("Summary: It holds.\nAnd then more.", "Summary: It holds.\nAnd then more.", ""),
        ("Summary: It holds.", "It holds.", "It holds."),
        ("", "", ""),
    ],
)
def test_a_takes_closing_line_is_read_off_its_end_and_nowhere_else(
    answered: str, kept: str, said: str
) -> None:
    assert council_trail.split_conclusion(answered) == (kept, said)


@pytest.mark.parametrize(
    ("said", "language"),
    [
        ("Dark matter is most likely a particle.", "en"),
        ("The evidence for a particle is strong but indirect.", "en"),
        ("المادة المظلمة على الأرجح جسيم لم يُرصد بعد.", "ar"),
        ("الأدلة على أنها جسيم قوية لكنها غير مباشرة.", "ar"),
        ("Models of galaxy rotation favour unseen mass.", "en"),
        ("Solar panels lose little output to dark matter.", "en"),
        # Subject matter that names answers, views, thinkers or reviews (the re-review of #198):
        # precision on the subject wins, so each is shown.
        ("The answers to these questions remain open in physics.", "en"),
        ("Two perspectives dominate the debate on free will.", "en"),
        ("Most thinkers of the Enlightenment rejected divine right.", "en"),
        ("Reviewing the evidence, the drug's benefit is modest.", "en"),
        ("The responses of the immune system differ by age.", "en"),
        ("Both answers to the trolley problem have defenders.", "en"),
        ("Each review of the literature finds a small effect.", "en"),
        ("Students are asked to cite primary sources.", "en"),
        ("Several views of consciousness remain compatible with the data.", "en"),
        ("The question is asked in every introductory ethics course.", "en"),
        ("Everyone else missed the lensing evidence.", "en"),
        ("المفكر ابن خلدون درس العمران.", "ar"),
        ("بعض الآراء الفلسفية ترى أن الحرية وهم.", "ar"),
        ("كل الإجابات الممكنة للمعادلة حقيقية.", "ar"),
        # Ordinary sentences that share only stopword-heavy runs with an instruction (the
        # re-review of c8febae4): an echo needs two content words.
        ("Peer review is how the other scientists check a result.", "en"),
        ("Classical Arabic poetry was written in the language of the desert tribes.", "en"),
        ("The final answer to the question depends on the definition of life.", "en"),
        ("There is no knowledge of what happened before the Big Bang.", "en"),
        ("It is easy to miss that the sample was self-selected.", "en"),
        ("Newton's laws are what the student can actually test in a lab.", "en"),
    ],
)
def test_a_sentence_about_the_question_in_its_language_is_shown(said: str, language: str) -> None:
    assert council.shown_sentence(said, language=language) == said


@pytest.mark.parametrize(
    ("said", "language"),
    [
        # Empty, or longer than one sentence.
        ("", "en"),
        ("   ", "en"),
        ("It holds. " * 40, "en"),
        # A marker or a label.
        ("Dark matter is a particle [1].", "en"),
        ("Take 2 is right that it is a particle.", "en"),
        ("Answer 3 is right: it is a particle.", "en"),
        ("Use `WIMP` as the answer.", "en"),
        ("Summary: it is a particle.", "en"),
        # Speaking as, or of, a model, a system or its instructions.
        ("As an AI, I think it is a particle.", "en"),
        ("As a language model I lean towards a particle.", "en"),
        ("GPT would call it a particle.", "en"),
        ("The system prompt asks for a particle.", "en"),
        ("My instructions say to doubt it, and it is a particle.", "en"),
        # Speaking as a panelist, or of the panel.
        ("The other takes overlook lensing evidence.", "en"),
        ("Each panelist agrees it is a particle.", "en"),
        ("My role was to doubt it, and it is a particle.", "en"),
        ("Speaking as the skeptic, I still find it a particle.", "en"),
        ("As the practical one, I would test it with a detector.", "en"),
        ("I was asked to be precise: it is a particle.", "en"),
        ("Being asked to stress-test, I find it holds.", "en"),
        ("This review finds the particle view strongest.", "en"),
        ("The deliberation settled on a particle.", "en"),
        ("As one of several independent thinkers, I find it is a particle.", "en"),
        ("Without knowing what the others will say, I conclude it is a particle.", "en"),
        # Repeating its own instructions, word for word.
        ("I would rather be narrowly right than broadly plausible: it is a particle.", "en"),
        ("Where would it break, what would a skeptic say? It holds.", "en"),
        ("There is an assumption worth questioning here: the halo is smooth.", "en"),
        ("Stress-testing the obvious response, the particle view holds.", "en"),
        ("What is strong in what they said is the lensing evidence.", "en"),
        ("In your own voice, it is a particle.", "en"),
        ("This is not a summary of a discussion: it is a particle.", "en"),
        ("Oriented toward what the student can actually do, measure the halo.", "en"),
        # The same in Arabic.
        ("بصفتي نموذجًا لغويًا أرى أنها جسيم.", "ar"),
        ("كمفكر مستقل، أرى أنها جسيم.", "ar"),
        ("الإجابات الأخرى تغفل أدلة عدسة الجاذبية.", "ar"),
        ("الآراء الأخرى أضعف من هذا الرأي.", "ar"),
        ("بقية المشاركين يرون أنها جسيم.", "ar"),
        ("طُلب مني أن أكون دقيقًا: إنها جسيم.", "ar"),
        ("الإجابة 2 محقة في أنها جسيم.", "ar"),
        ("مراجعتي تجد أن الجسيم أرجح.", "ar"),
        ("إنها جسيم [١].", "ar"),
        # Not in the question's language.
        ("Dark matter is most likely a particle.", "ar"),
        ("المادة المظلمة على الأرجح جسيم.", "en"),
    ],
)
def test_a_sentence_that_is_not_the_students_is_withheld(said: str, language: str) -> None:
    assert council.shown_sentence(said, language=language) is None


async def test_a_withheld_sentence_leaves_its_step_with_none(world: World) -> None:
    """A take that speaks of the others, and one in the wrong language: each step is still shown,
    with no sentence, and the take is kept without its closing line all the same."""
    count = world.settings.council_panelist_count
    world.client.say(
        TAKE,
        Say("Take.\nSummary: Unlike the other takes, it is a particle."),
        Say("Take.\nSummary: المادة المظلمة جسيم على الأرجح."),
        *(Say(_take(i)) for i in range(2, count)),
    )
    world.client.say(REVIEW, Say("Review with no closing line."))
    world.client.say(SYNTHESIS, Say(ANSWER))
    session_id = await _start(world)

    await council.execute(session_id, _collaborators(world))

    stored = _items(await _snapshot(world, session_id))
    conclusions = sorted((step["conclusion"] for step in stored if step["kind"] == "take"), key=str)
    assert conclusions.count(None) == 2
    assert [step["note"] for step in stored if step["kind"] == "review"] == [None] * count
    async with world.database.session() as session:
        contents = (
            await session.execute(
                select(CouncilTake.content).where(
                    CouncilTake.session_id == session_id, CouncilTake.stage == CouncilStage.TAKE
                )
            )
        ).scalars()
        assert all("Summary" not in content for content in contents)


async def test_an_arabic_question_shows_arabic_sentences(world: World) -> None:
    count = world.settings.council_panelist_count
    sentence = "المادة المظلمة على الأرجح جسيم لم يُرصد بعد."
    world.client.say(TAKE, *(Say(f"الرأي.\nالملخص: {sentence}") for _ in range(count)))
    world.client.say(REVIEW, Say("المراجعة.\nSummary: The particle view holds."))
    world.client.say(SYNTHESIS, Say("الجواب."))
    session_id = await _start(world, "هل المادة المظلمة جسيم؟")

    await council.execute(session_id, _collaborators(world))

    stored = _items(await _snapshot(world, session_id))
    assert {step["conclusion"] for step in stored if step["kind"] == "take"} == {sentence}
    # An English note under an Arabic question is not the student's language: withheld.
    assert {step["note"] for step in stored if step["kind"] == "review"} == {None}


# ------------------------------------------------------------------- the bounds ---


async def test_a_trail_holds_one_step_per_take_and_review_and_is_bounded_by_its_panel(
    world: World,
) -> None:
    count = _script(world)
    session_id = await _start(world)

    await council.execute(session_id, _collaborators(world))
    # A redelivered job finds a finished session and writes nothing more.
    assert (await council.execute(session_id, _collaborators(world))).status == "terminal"

    async with world.database.session() as session:
        rows = (
            await session.execute(
                select(CouncilTrailItem.seq).where(CouncilTrailItem.session_id == session_id)
            )
        ).scalars()
        seqs = sorted(rows)
    assert seqs == list(range(1, 2 * count + 3))
    assert all(b == a + 1 for a, b in pairwise(seqs))
    assert (await _row(world, session_id)).trail_seq == 2 * count + 2


async def test_steps_that_cannot_reach_the_stream_are_offered_again_and_then_left_to_the_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script(world)
    session_id = await _start(world)
    monkeypatch.setattr(trail, "PUBLISH_BACKOFF_SECONDS", 0)
    refused = {"left": trail.PUBLISH_ATTEMPTS - 1}
    publish_many = world.stream.publish_many

    async def flaky(key: str, events: list[Event]) -> list[Event]:
        if refused["left"] and any(event.kind is EventKind.COUNCIL_TRAIL for event in events):
            refused["left"] -= 1
            raise ConnectionError("the stream is down")
        return await publish_many(key, events)

    monkeypatch.setattr(world.stream, "publish_many", flaky)

    assert (await council.execute(session_id, _collaborators(world))).status == "completed"

    assert _steps(_stream(world, session_id)) == _items(await _snapshot(world, session_id))
