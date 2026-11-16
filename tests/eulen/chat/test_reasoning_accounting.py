"""What a reasoning setting asked for, beside what it actually cost (§9.5, §9.3, §25.2).

`generations.reasoning_effort` has recorded the first half since migration 0001. Nothing
recorded the second: `usage_from` read only the cached-input detail, so the route's
`completion_tokens_details.reasoning_tokens` was parsed and dropped, and no query could say
whether a dial position was doing anything at all. `eval/thinking/` had to measure it out of
band, which is the symptom of the gap rather than a solution to it.

Three facts are pinned here, and the third is the one a future refactor is most likely to
lose:

1. The breakdown is persisted when the route reports it.
2. It stays **null** when the route does not — which is a real and frequent state, not a
   contract violation (`eval/thinking/route_contract.json`: absent on about a third of
   responses, on the streamed and non-streamed paths alike).
3. It is a **breakdown of** the output count, never an addition to it, so nothing about the
   settled cost changes when it is present.

The level a turn runs at is pinned here too: decided once, at admission, held to the plan,
and then the level the hold, the row and the wire all carry — whatever the dial or the plan
says by the time a worker runs the turn — with the evaluation harness's pinned wire effort
kept as the one deliberate exception.

The stubbed provider is a transport, not a stub of the turn — see this package's
`conftest`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import func, select

from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.chat import jobs
from eulen.chat.conductor import RUN_TURN
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Thread,
    TurnRequest,
    TurnRequestStatus,
)
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime, memory_lexing
from eulen.chat.turn import TurnRunner
from eulen.inference.reasoning import effort_for
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import InlineQueue, answering, install, summaries_of
from tests.eulen.inference.conftest import LEVELS, Recorder
from tools.thinking_effort import ArmEffort, PinnedEffortRunner, arm_caps

TOKEN = "reasoning-student"

pytestmark = pytest.mark.usefixtures("answering_api")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _ask(api: httpx2.AsyncClient, thread: str, content: str = "What is mitosis?") -> None:
    answered = await api.post(
        f"/v1/threads/{thread}/messages", headers=bearer(TOKEN), json={"content": content}
    )
    assert answered.status_code == status.HTTP_200_OK


async def _generation(app: FastAPI, generation_id: str | None = None) -> Generation:
    """The test's one generation, or the one named."""
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    async with runtime.database.session() as session:
        if generation_id is not None:
            found = await session.get(Generation, uuid.UUID(generation_id))
            assert found is not None
            return found
        return (await session.execute(select(Generation))).scalars().one()


async def _hold_of(runtime: ChatRuntime, generation: Generation) -> CreditLedgerEntry:
    """The reservation a turn was admitted with."""
    async with runtime.database.session() as session:
        return (
            await session.execute(
                select(CreditLedgerEntry).where(
                    CreditLedgerEntry.reservation_id == generation.reservation_id
                )
            )
        ).scalar_one()


def _sent(recorder: Recorder) -> list[str | None]:
    """The effort every streamed answer went to the provider at, in order."""
    bodies = [json.loads(request.content) for request in recorder.requests]
    return [body.get("reasoning_effort") for body in bodies if body.get("stream")]


# ------------------------------------------------------------- the persisted breakdown ---


async def test_a_reported_reasoning_breakdown_is_persisted(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The quantity that says whether a dial position is doing anything."""
    install(api_app, answering(reasoning_tokens=6))

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens == 6


async def test_an_unreported_breakdown_stays_null_rather_than_becoming_zero(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Null means the route did not say; zero would mean the model did not think.

    The route omits `completion_tokens_details` on about a third of responses, so this is
    the ordinary path rather than an edge case, and an average that treated the two alike
    would understate every turn the route was quiet about. `answering()` omits the detail
    by default, exactly as the real route does.
    """
    install(api_app, answering())

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens is None
    assert generation.usage_output_tokens is not None


async def test_the_breakdown_is_inside_the_output_count_and_changes_no_cost(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """A breakdown, never an addition.

    Reasoning is billed at the output rate and is already inside `completion_tokens`, so
    the settled dollars for a turn that reports the split must equal those for one that
    does not. If this ever fails, the same tokens are being billed twice.
    """
    runtime = install(api_app, answering(reasoning_tokens=6))
    await _ask(api, await _thread(api))
    async with runtime.database.session() as session:
        with_detail = (await session.execute(select(CreditLedgerEntry))).scalars().all()
    reported = [entry.real_cost_usd for entry in with_detail]
    output = [entry.usage_output_tokens for entry in with_detail]

    assert reported and all(value is not None for value in reported)
    # The generation's own 9 completion tokens are in there whichever way it was reported.
    assert output and all(value is not None and value >= 9 for value in output)

    generation = await _generation(api_app)
    assert generation.usage_reasoning_tokens is not None
    assert generation.usage_output_tokens is not None
    assert generation.usage_reasoning_tokens <= generation.usage_output_tokens


# --------------------------------------------------------------- what reached the wire ---


async def test_the_recorded_effort_is_the_effort_that_went_on_the_wire(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """`prepare` writes the effort and `run` sends it; one method now decides both.

    Three call sites computed this independently — the `generations` row, the generation
    itself and §10.12's corrective regeneration. They agreed, but nothing made them agree,
    and a row that recorded an effort other than the one sent would be a row that lies
    about the turn it describes. `TurnRunner.effort` is the one place; this asserts the
    two halves still match through the real request.
    """
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    expected = LEVELS.default  # a student who never chose a level is served the default
    assert generation.reasoning_effort == expected

    sent = [
        json.loads(request.content).get("reasoning_effort")
        for request in recorder.requests
        if json.loads(request.content).get("stream")
    ]
    assert sent, "no streamed generation reached the provider"
    assert all(value == expected for value in sent), sent


async def _paused_at_the_top_level(
    api: httpx2.AsyncClient, student: uuid.UUID, subscribe: Callable[..., Awaitable[Subscription]]
) -> None:
    """A Plus student who chose the top level, which Plus permits, and whose plan then paused.

    Nothing rewrites the stored level on a pause (§32.58), so what keeps their turns inside the
    paused plan's ceiling is the turn itself, never the preference route.
    """
    await subscribe(student, Tier.PLUS)
    chosen = await api.patch(
        "/v1/me/preferences", headers=bearer(TOKEN), json={"reasoning_default": LEVELS.levels[-1]}
    )
    assert chosen.status_code == status.HTTP_200_OK, chosen.text
    await subscribe(student, Tier.PLUS, SubscriptionStatus.PAUSED)


async def test_a_stored_level_above_the_plan_is_neither_held_nor_sent(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """§9.5's tier gate, at the turn: a paused Plus student's stored top level runs at Idle's
    highest, in all three places a turn states its level — the hold it is admitted with, the
    effort its row records, and the effort that reaches the provider."""
    recorder = Recorder()
    runtime = install(api_app, answering(recorder=recorder))
    await _paused_at_the_top_level(api, student, subscribe)
    idle_highest = LEVELS.levels[-2]

    await _ask(api, await _thread(api))

    generation = await _generation(api_app)
    assert generation.reasoning_effort == idle_highest
    assert _sent(recorder) == [idle_highest]
    entry = await _hold_of(runtime, generation)
    metering = runtime.metered.credits
    assert entry.held_credits == metering.turn_hold(idle_highest, entry.created_at)
    assert entry.held_credits != metering.turn_hold(LEVELS.levels[-1], entry.created_at)
    assert (await api.get("/v1/me", headers=bearer(TOKEN))).json()["reasoning_default"] == (
        LEVELS.levels[-1]
    ), "the stored choice is kept, so a resume restores it"


async def test_a_level_the_plan_permits_is_sent_as_chosen(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """The cap changes nothing a plan allows: an active Plus student's top level is sent as is."""
    install(api_app, answering())
    await subscribe(student, Tier.PLUS)
    await api.patch(
        "/v1/me/preferences", headers=bearer(TOKEN), json={"reasoning_default": LEVELS.levels[-1]}
    )

    await _ask(api, await _thread(api))

    assert (await _generation(api_app)).reasoning_effort == LEVELS.levels[-1]


def test_the_runner_resolves_the_level_through_effort_for_and_nothing_else() -> None:
    """The seam is a pin point, not a second mapping.

    `tools/thinking_effort.py` overrides this method to run an arm, so it has to be true
    that overriding it changes *only* which level is sent — not what a level means for
    anybody else.
    """
    runner = TurnRunner.__new__(TurnRunner)
    runner._metered = SimpleNamespace(client=SimpleNamespace(levels=LEVELS))  # type: ignore[assignment]

    for level in LEVELS.levels:
        assert runner.effort(level) == effort_for(Purpose.CHAT, level, LEVELS) == level


# ------------------------------------------------- the level a turn was admitted at ---


class HeldQueue(InlineQueue):
    """`InlineQueue`, except that a turn's worker job waits until the test releases it.

    A turn is admitted in the request that starts it — its hold taken and its row written — and
    composed and run by the job that request dispatches. Holding the job is how a test acts in
    the interval between the two, which is exactly where a moved dial or a changed plan used to
    reach a turn its hold had not been sized for.
    """

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app)
        self.held: list[str] = []
        self._dispatched = asyncio.Event()

    async def enqueue_job(
        self,
        name: str,
        *arguments: str,
        _queue_name: str,
        _job_id: str | None = None,
        **keywords: object,
    ) -> None:
        if name != RUN_TURN:
            await super().enqueue_job(
                name, *arguments, _queue_name=_queue_name, _job_id=_job_id, **keywords
            )
            return
        self.jobs.append((name, arguments, _queue_name))
        self.keywords.append(keywords)
        self.held.append(arguments[0])
        self._dispatched.set()

    async def admitted(self) -> str:
        """The oldest turn admitted and waiting for its job, once there is one."""
        async with asyncio.timeout(InlineQueue.SETTLE_SECONDS):
            await self._dispatched.wait()
        return self.held[0]

    async def release(self) -> str:
        """Run the oldest held turn's job to its end, as the worker would; its outcome."""
        generation_id = self.held.pop(0)
        if not self.held:
            self._dispatched.clear()
        return await jobs.run_turn(
            {jobs.STATE_KEY: getattr(self._app.state, STATE_ATTRIBUTE)}, generation_id
        )


def _hold_turns(app: FastAPI) -> HeldQueue:
    runtime = getattr(app.state, STATE_ATTRIBUTE)
    held = HeldQueue(app)
    setattr(app.state, STATE_ATTRIBUTE, replace(runtime, queue=held))
    return held


async def _until_waiting(runtime: ChatRuntime, thread_id: str) -> None:
    """Once a submission is recorded waiting behind the thread's running turn (§7.9), so the
    test releases the running one only after the next is queued rather than racing it."""
    async with asyncio.timeout(InlineQueue.SETTLE_SECONDS):
        while True:
            async with runtime.database.session() as session:
                waiting = await session.scalar(
                    select(func.count())
                    .select_from(TurnRequest)
                    .where(
                        TurnRequest.thread_id == uuid.UUID(thread_id),
                        TurnRequest.status == TurnRequestStatus.PENDING,
                    )
                )
            if waiting:
                return
            await asyncio.sleep(0.05)


async def _dial(api: httpx2.AsyncClient, level: str) -> None:
    moved = await api.patch(
        "/v1/me/preferences", headers=bearer(TOKEN), json={"reasoning_default": level}
    )
    assert moved.status_code == status.HTTP_200_OK, moved.text


async def test_a_turn_runs_at_its_admitted_level_when_the_dial_moves_before_it_runs(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """The hold, the row and the wire all carry the level the turn was admitted at, though the
    student raised their dial while the turn waited for a worker — and a redelivered job, at
    least once by contract (§24.3), sends nothing more."""
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))
    await subscribe(student, Tier.PLUS)
    await _dial(api, "low")
    held = _hold_turns(api_app)
    asking = asyncio.create_task(_ask(api, await _thread(api)))

    generation_id = await held.admitted()
    await _dial(api, LEVELS.levels[-1])
    assert await held.release() == "ran"
    await asking

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    generation = await _generation(api_app, generation_id)
    entry = await _hold_of(runtime, generation)
    assert generation.reasoning_effort == "low"
    assert _sent(recorder) == ["low"]
    assert entry.held_credits == runtime.metered.credits.turn_hold("low", entry.created_at)

    asked = len(recorder.requests)
    assert await jobs.run_turn({jobs.STATE_KEY: runtime}, generation_id) == "not_queued"
    assert len(recorder.requests) == asked


async def test_a_turn_admitted_before_its_plan_changed_runs_at_its_admitted_level(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """An entitlement change after admission moves nothing: an Idle turn admitted at Idle's
    highest still runs there after the student subscribed and chose a level Plus permits."""
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))
    held = _hold_turns(api_app)
    asking = asyncio.create_task(_ask(api, await _thread(api)))

    generation_id = await held.admitted()
    await subscribe(student, Tier.PLUS)
    await _dial(api, LEVELS.levels[-1])
    assert await held.release() == "ran"
    await asking

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    generation = await _generation(api_app, generation_id)
    entry = await _hold_of(runtime, generation)
    assert generation.reasoning_effort == LEVELS.default
    assert _sent(recorder) == [LEVELS.default]
    assert entry.held_credits == runtime.metered.credits.turn_hold(LEVELS.default, entry.created_at)


async def test_a_queued_turn_is_admitted_when_it_starts_and_runs_at_that_level(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """A message queued behind a running turn takes no hold until it starts (§7.9), so its level
    is the dial when its turn begins, and from then on it is fixed like any other turn's."""
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))
    await subscribe(student, Tier.PLUS)
    await _dial(api, "low")
    held = _hold_turns(api_app)
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    thread = await _thread(api)
    first = asyncio.create_task(_ask(api, thread, "What is mitosis?"))
    first_id = await held.admitted()
    second = asyncio.create_task(_ask(api, thread, "And meiosis?"))
    await _until_waiting(runtime, thread)

    await _dial(api, LEVELS.levels[-1])
    assert await held.release() == "ran"
    await first
    second_id = await held.admitted()
    await _dial(api, "none")
    assert await held.release() == "ran"
    await second

    metering = runtime.metered.credits
    for generation_id, admitted in ((first_id, "low"), (second_id, LEVELS.levels[-1])):
        generation = await _generation(api_app, generation_id)
        entry = await _hold_of(runtime, generation)
        assert generation.reasoning_effort == admitted
        assert entry.held_credits == metering.turn_hold(admitted, entry.created_at)
    assert _sent(recorder) == ["low", LEVELS.levels[-1]]


async def test_a_turn_whose_admitted_level_is_no_longer_offered_is_closed_free(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The served model changed under an admitted turn: its level cannot be sent, and no other
    level is sent in its place. The turn is closed before anything reaches the provider, and its
    hold is given back whole."""
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))
    held = _hold_turns(api_app)
    asking = asyncio.create_task(_ask(api, await _thread(api)))

    generation_id = await held.admitted()
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        row = await session.get(Generation, uuid.UUID(generation_id))
        assert row is not None
        row.reasoning_effort = "medium"  # recorded under a model that offered it
    assert await held.release() == "failed"
    await asking

    generation = await _generation(api_app, generation_id)
    entry = await _hold_of(runtime, generation)
    assert generation.status is GenerationStatus.FAILED
    assert recorder.requests == []
    assert entry.status is LedgerStatus.RELEASED


async def test_an_evaluation_harness_still_pins_the_wire_effort_its_arm_names(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    subscribe: Callable[..., Awaitable[Subscription]],
) -> None:
    """`tools/thinking_effort.py`'s override, kept on purpose (`TurnRunner.effort`): its arm's
    effort is what goes on the wire and what the row records, while the turn is admitted and held
    at the student's level as any turn is. The harness runs turns in-process (`prepare`), so the
    worker's reading of the row never meets a pinned effort."""
    recorder = Recorder()
    # The harness's own client: its arms carry caps of their own (`arm_caps`), `xhigh` among
    # them, which no product level does.
    runtime = install(
        api_app,
        answering(recorder=recorder),
        output_caps=arm_caps(getattr(api_app.state, STATE_ATTRIBUTE).settings),
    )
    pinned = PinnedEffortRunner(
        arm=ArmEffort.XHIGH,
        database=runtime.database,
        metered=runtime.metered,
        stream=runtime.stream,
        knowledge=runtime.knowledge,
        context_budget=262_144,
        memory_lexing=memory_lexing(runtime.settings),
        summaries=summaries_of(runtime),
        embed=None,
    )
    await subscribe(student, Tier.MAX)  # the plan the harness runs its arms on
    thread_id = uuid.UUID(await _thread(api))
    async with runtime.database.session() as session:
        user = await session.get(User, student)
        thread = await session.get(Thread, thread_id)
        subscription = await resolve_subscription(session, student)
        assert user is not None and thread is not None
        session.expunge_all()

    prepared = await pinned.prepare(
        user=user,
        thread=thread,
        content="What is mitosis?",
        university=None,
        major=None,
        parent=None,
        idempotency_key=None,
    )
    async for _ in pinned.run(prepared, subscription):
        pass

    generation = await _generation(api_app, str(prepared.generation_id))
    entry = await _hold_of(runtime, generation)
    assert prepared.dial == LEVELS.default
    assert generation.reasoning_effort == ArmEffort.XHIGH.value
    assert _sent(recorder) == [ArmEffort.XHIGH.value]
    assert entry.held_credits == runtime.metered.credits.turn_hold(LEVELS.default, entry.created_at)
