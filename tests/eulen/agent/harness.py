"""A run's whole lifecycle against real Postgres and nothing else (F1, F5, F6 of the
agentic-boundary audit).

**What is real and what is a double, and why that line.** Everything a run *decides* is real:
the schema, the ledger, `CreditService`, the lease, the checkpoint, the thread and its
delivery, `settle` and `release`. What is replaced is only what would otherwise need Redis or a
provider: the token buckets (`FakeBuckets`, which admits everything and counts), admission, the
model (`ScriptedClient`, answering per purpose from a script), the retrieval hierarchy
(`retrieval.descend`, patched by the test), and the streams and notifier, which record what they
were given. So a test here can stop a run at any call, restart it, and read the ledger — which
is the only way the properties these tests pin (nothing lost, nothing charged twice, nothing
delivered after a Cancel) can be seen to hold, and it runs in seconds without a broker.
"""

from __future__ import annotations

import asyncio
import json
import uuid
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession

from config import Environment, load_settings
from config.base import AppSettings
from eulen.accounts.buckets import (
    AdjustResult,
    BucketRow,
    Capacities,
    MirrorRows,
    Outcome,
    PoolState,
    SpendResult,
    SpendSource,
)
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import ComputePurpose, Purpose
from eulen.accounts.metering import CreditBucket, OverageBalance, Pool, WebSearchQuota, Window
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.chat import service as chat_service
from eulen.chat.models import Thread
from eulen.chat.streaming import Event
from eulen.data.engine import Database
from eulen.inference.client import Completion, InferenceRequest, ProviderError, Usage
from eulen.inference.reasoning import ReasoningLevels, reasoning_levels
from eulen.inference.structured import StructuredResult
from eulen.inference.wire import Message, ToolCall
from eulen.knowledge.corpus import Embedded
from eulen.knowledge.passages import Passage
from eulen.knowledge.retrieval import Grounding
from eulen.knowledge.sources import SourceKind
from eulen.services.models import Notification, NotificationCategory
from tests.conftest import CATALOGUED_CHAT_MODEL
from tests.eulen.accounts.test_cost_ceiling import spent
from tests.eulen.services.written import written


class _Connection:
    is_configured = False


class FakeBuckets:
    """`BucketEngine`'s surface over memory: every window starts effectively unbounded and
    every spend is deducted, so a run is never refused for want of credits unless a test
    narrows a window itself.

    **It has to cover the move path too, because that is where a settle lands.** A signed
    effect reaches the live balances through the metering outbox, which applies it with
    `lock_mirror`, `adjust` and `write_back` (`eulen.accounts.movements`) — so this double
    implements those three and nothing else of the engine's mirror machinery. `lock_mirror`
    hands back unsaved rows, which is all `write_back` writes to; the balance this test
    reads is `remaining`, which `adjust` has already moved.
    """

    connection = _Connection()

    def __init__(self) -> None:
        self.remaining: dict[tuple[uuid.UUID, Pool], dict[Window, Decimal]] = {}
        self.overage: dict[uuid.UUID, Decimal] = {}
        self.calls = 0
        self._applied: set[str] = set()

    def _state(self, user_id: uuid.UUID, pool: Pool) -> dict[Window, Decimal]:
        return self.remaining.setdefault(
            (user_id, pool),
            {Window.FIVE_HOURS: Decimal(10**9), Window.FIVE_DAYS: Decimal(10**9)},
        )

    def _result(
        self,
        outcome: Outcome,
        user_id: uuid.UUID,
        pool: Pool,
        capacities: Capacities,
        now: datetime,
    ) -> SpendResult:
        state = PoolState(
            pool=pool,
            remaining=dict(self._state(user_id, pool)),
            capacity={window: capacities.capacity(window) for window in Window},
            refilled_to=dict.fromkeys(Window, now),
        )
        return SpendResult(
            outcome=outcome,
            pool=pool,
            state=state,
            overage_remaining=self.overage.get(user_id, Decimal(0)),
        )

    async def spend(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        cost: Decimal,
        capacities: Capacities,
        now: datetime,
        source: SpendSource = SpendSource.ANY,
        op_id: str | None = None,
    ) -> SpendResult:
        """Check `cost` against both of `pool`'s windows and deduct, or refuse.

        `op_id` names the operation the decision belongs to and is taken for the
        interface's sake; it decides nothing here, because nothing in this double is asked
        the same operation twice — `Movements.land` answers a terminal movement before it
        reaches the engine. The once-per-operation guarantee is the real script's, and it is
        pinned against the real engine (`tests/eulen/accounts/test_movements.py`,
        `test_admission.py`)."""
        state = self._state(user_id, pool)
        self.calls += 1
        if cost > 0 and any(state[window] < cost for window in Window):
            return self._result(Outcome.BLOCKED, user_id, pool, capacities, now)
        for window in Window:
            state[window] -= cost
        return self._result(Outcome.ALLOWED_FROM_WINDOW, user_id, pool, capacities, now)

    async def read(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        capacities: Capacities,
        now: datetime,
    ) -> SpendResult:
        return self._result(Outcome.ALLOWED_FROM_WINDOW, user_id, pool, capacities, now)

    async def adjust(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        amount: Decimal,
        capacities: Capacities,
        to_overage: bool,
        now: datetime,
        op_id: str,
    ) -> AdjustResult:
        """Land one signed effect, once per `op_id`, exactly as the real script does."""
        already_applied = op_id in self._applied
        if not already_applied:
            self._applied.add(op_id)
            if to_overage:
                self.overage[user_id] = self.overage.get(user_id, Decimal(0)) + amount
            else:
                state = self._state(user_id, pool)
                for window in Window:
                    state[window] += amount
        return AdjustResult(
            state=PoolState(
                pool=pool,
                remaining=dict(self._state(user_id, pool)),
                capacity={window: capacities.capacity(window) for window in Window},
                refilled_to=dict.fromkeys(Window, now),
            ),
            overage=self.overage.get(user_id, Decimal(0)),
            already_applied=already_applied,
        )

    async def lock_mirror(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        pool: Pool,
        capacities: Capacities,
        now: datetime,
    ) -> MirrorRows:
        """Unsaved rows for `write_back` to write to. Nothing here is ever persisted."""
        row_type: type[CreditBucket] | type[WebSearchQuota] = (
            WebSearchQuota if pool is Pool.WEB_SEARCH else CreditBucket
        )
        windows: dict[Window, BucketRow] = {
            window: row_type(
                user_id=user_id,
                window=window,
                balance=self._state(user_id, pool)[window],
                last_refill_at=now,
                capacity=capacities.capacity(window),
                refill_per_second=capacities.refill_per_second(window),
            )
            for window in Window
        }
        return MirrorRows(
            windows=windows,
            overage=OverageBalance(user_id=user_id, balance=self.overage.get(user_id, Decimal(0))),
        )

    def credits_of(self, user_id: uuid.UUID, pool: Pool = Pool.GENERAL) -> Decimal:
        """What the five-hour window holds, to compare before and after a run."""
        return self._state(user_id, pool)[Window.FIVE_HOURS]


@dataclass(slots=True)
class _Lease:
    admitted_at: datetime | None = None


class FakeAdmission:
    """§20.2's admission, admitting at once."""

    def __init__(self) -> None:
        self.admitted = 0

    @asynccontextmanager
    async def admit(self, priority: object, on_queued: object = None) -> AsyncIterator[_Lease]:
        self.admitted += 1
        yield _Lease(admitted_at=datetime.now(UTC))

    async def record_success(self, lease: object) -> None: ...

    async def record_failure(self, lease: object) -> None: ...

    def retain(self, lease: object, seconds: float) -> None: ...


# ------------------------------------------------------------------------ the model ---


@dataclass(slots=True)
class Say:
    """An answer. `before` runs first — how a test acts at the one moment a call is provably
    in flight."""

    text: str
    before: Callable[[], Awaitable[None]] | None = None
    input_tokens: int = 1_000
    output_tokens: int = 200


@dataclass(slots=True)
class Call:
    """A completion asking for these searches, in one turn."""

    queries: tuple[str, ...]
    before: Callable[[], Awaitable[None]] | None = None


@dataclass(slots=True)
class Load:
    """A completion asking to load one of Eulen's skills into the run (`load_skill`, §15.6)."""

    skill: str
    before: Callable[[], Awaitable[None]] | None = None


@dataclass(slots=True)
class Fail:
    """The provider is unavailable for this call."""

    before: Callable[[], Awaitable[None]] | None = None


@dataclass(slots=True)
class Interrupt:
    """The worker is told to shut down while this call is in flight."""


Step = Say | Call | Load | Fail | Interrupt


class ScriptedClient:
    """`InferenceClient`'s surface, answering from a script keyed by purpose.

    Each purpose has its own queue of steps; the last repeats, so a loop that asks more often
    than a test scripted still gets a coherent answer. Every request is recorded.

    Research tasks run at once, so which asks first is not a test's to know: `research` scripts
    one task's steps by the question it was set, and a task nobody scripted takes the purpose's.
    """

    def __init__(self) -> None:
        self.model = CATALOGUED_CHAT_MODEL
        self.script: dict[str, list[Step]] = {}
        self.tasks: dict[str, list[Step]] = {}
        self.requests: list[InferenceRequest] = []
        self.longest_answer = 4_096

    def say(self, purpose: str, *steps: Step) -> None:
        self.script.setdefault(purpose, []).extend(steps)

    def research(self, question: str, *steps: Step) -> None:
        self.tasks.setdefault(question, []).extend(steps)

    def asked_to_find(self, question: str) -> list[InferenceRequest]:
        """The requests one task made, told by the question in its brief."""
        return [
            request
            for request in self.requests
            if any(f"Find out: {question}\n" in message.content for message in request.messages)
        ]

    def calls(self, purpose: str) -> list[InferenceRequest]:
        return [request for request in self.requests if request.purpose.value == purpose]

    @property
    def levels(self) -> ReasoningLevels:
        """The configured levels, as `InferenceClient.levels` gives the request builders."""
        return reasoning_levels(load_settings(Environment.TEST))

    def max_output_tokens(self, effort: str) -> int:
        return self.longest_answer

    def output_bound(self, request: InferenceRequest) -> int:
        """The cap `request` is sent with: its effort's, or its own tighter bound — as
        `InferenceClient.output_bound` does, which is what a hold is sized from."""
        if request.max_output_tokens is None:
            return self.max_output_tokens(request.effort)
        return min(self.max_output_tokens(request.effort), request.max_output_tokens)

    def _next(self, purpose: str) -> Step:
        steps = self.script.get(purpose)
        if not steps:
            if purpose == Purpose.SKILL_SELECTION.value:
                # A selection nobody scripted selects nothing (§15.6), as a real one usually does.
                return Say(json.dumps({"skills": []}))
            return Say(f"{purpose} answer")
        return steps.pop(0) if len(steps) > 1 else steps[0]

    def _step(self, request: InferenceRequest) -> Step:
        for question, steps in self.tasks.items():
            if any(f"Find out: {question}\n" in message.content for message in request.messages):
                return steps.pop(0) if len(steps) > 1 else steps[0]
        return self._next(request.purpose.value)

    async def complete(self, request: InferenceRequest) -> Completion:
        self.requests.append(request)
        provider_request_id = f"request-{len(self.requests)}"
        step = self._step(request)
        if isinstance(step, Interrupt):
            raise asyncio.CancelledError
        if step.before is not None:
            await step.before()
        if isinstance(step, Fail):
            raise ProviderError("the provider is unavailable")
        if isinstance(step, Call | Load):
            calls = (
                tuple(
                    ToolCall(
                        id=f"call-{len(self.requests)}-{index}",
                        name="search",
                        arguments=json.dumps({"query": query}),
                    )
                    for index, query in enumerate(step.queries)
                )
                if isinstance(step, Call)
                else (
                    ToolCall(
                        id=f"call-{len(self.requests)}-0",
                        name="load_skill",
                        arguments=json.dumps({"skill": step.skill}),
                    ),
                )
            )
            message = Message.assistant("", tool_calls=calls)
            return Completion(
                message=message,
                usage=Usage(input_tokens=800, cached_input_tokens=0, output_tokens=60),
                finish_reason="tool_calls",
                provider_request_id=provider_request_id,
            )
        return Completion(
            message=Message.assistant(step.text),
            usage=Usage(
                input_tokens=step.input_tokens,
                cached_input_tokens=0,
                output_tokens=step.output_tokens,
            ),
            finish_reason="stop",
            provider_request_id=provider_request_id,
        )


class ScriptedStructured:
    """`StructuredOutput`'s `parse`, answering the plan from the same script (`plan`) and a skill
    selection from its own (`skill_selection`, an empty selection unless a test scripts one)."""

    def __init__(self, client: ScriptedClient) -> None:
        self._client = client

    async def parse(
        self,
        request: InferenceRequest,
        response_model: type[Any],
        *,
        allow_retry: bool,
        on_discarded: Callable[[Usage], None] | None = None,
    ) -> StructuredResult[Any]:
        """One scripted answer, or the scripted failure — never a discarded attempt.

        `on_discarded` is part of the interface `MeteredTurn.parse` calls with, and this
        double never makes the retry it reports on: the plan is answered once from the
        script, so there is no answer whose output was thrown away. Accepted because the
        caller always passes it, unused for that reason.
        """
        self._client.requests.append(request)
        selection = request.purpose is Purpose.SKILL_SELECTION
        step = self._client._next(Purpose.SKILL_SELECTION.value if selection else "plan")
        if isinstance(step, Interrupt):
            raise asyncio.CancelledError
        if step.before is not None:
            await step.before()
        if isinstance(step, Fail):
            raise ProviderError("the provider is unavailable")
        assert isinstance(step, Say)
        return StructuredResult(
            value=response_model.model_validate(json.loads(step.text)),
            usage=Usage(input_tokens=500, cached_input_tokens=0, output_tokens=80),
        )


# ----------------------------------------------------------------- what is recorded ---


class RecordingStream:
    """A `GenerationStream`, `ThreadActivity` or `NotificationStream` keeping what it is given."""

    def __init__(self) -> None:
        self.published: list[tuple[str, Event]] = []

    async def publish(self, key: str, event: Event) -> Event:
        self.published.append((key, event))
        return event

    async def publish_many(self, key: str, events: list[Event]) -> list[Event]:
        return [await self.publish(key, event) for event in events]

    def kinds(self, key: str | None = None) -> list[str]:
        return [event.kind.value for stream, event in self.published if key in (None, stream)]


class RecordingNotifier:
    def __init__(self) -> None:
        self.raised: list[dict[str, Any]] = []

    async def record_for(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        *,
        category: NotificationCategory,
        payload: dict[str, Any],
    ) -> Notification:
        written(category, payload)
        row = Notification(user_id=user_id, category=category, payload=payload)
        session.add(row)
        await session.flush()
        return row

    async def deliver(self, row: Notification, *, at: datetime) -> None:
        self.raised.append(
            {"user_id": row.user_id, "category": row.category, "payload": row.payload, "at": at}
        )


@dataclass(slots=True)
class World:
    """Everything a lifecycle test needs, built once."""

    database: Database
    settings: AppSettings
    buckets: FakeBuckets
    credits: CreditService
    client: ScriptedClient
    structured: ScriptedStructured
    admission: FakeAdmission
    stream: RecordingStream
    activity: RecordingStream
    notifications: RecordingStream
    notifier: RecordingNotifier
    knowledge: Any
    retrieval: Any = None
    user: User = field(init=False)
    thread_id: uuid.UUID = field(init=False)

    def subscription(self, tier: Tier = Tier.MAX) -> Subscription:
        return Subscription(user_id=self.user.id, tier=tier, status=SubscriptionStatus.ACTIVE)


async def leave_room(world: World, room: Decimal) -> None:
    """Spend all but `room` of what the student may cost in 31 days (§32.110)."""
    now = datetime.now(UTC)
    ceiling = world.credits._ceiling_credits(world.subscription(), now)
    await spent(world.database, world.user.id, ceiling - room, at=now)


def passage(label: str, *, document: uuid.UUID | None = None, size: int = 300) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=document or uuid.uuid4(),
        document_title=f"Title {label}",
        text=f"{label}: " + ("mitosis separates chromosomes into nuclei " * 20)[:size],
        disclosure="Course material",
        score=1.0,
    )


EMBEDDING_MODEL = "qwen/qwen3-embedding-4b"


_EMBEDDING_DIMENSION = 64


def _stand_in_vector(text: str) -> list[float]:
    """Deterministic character-bigram vectors for wiring tests only.

    This double carries no semantic-quality guarantee and cannot validate thresholds.
    `crc32` makes it stable across processes, unlike Python's salted `hash`.
    """
    folded = "".join(character for character in text.casefold() if character.isalnum())
    counts = [0.0] * _EMBEDDING_DIMENSION
    for start in range(len(folded) - 1):
        counts[zlib.crc32(folded[start : start + 2].encode("utf-8")) % _EMBEDDING_DIMENSION] += 1.0
    return counts


class Embedder:
    """`chat.runtime.build_embedder`'s function: a vector per string and the call it cost, or no
    vector (and no call, as the real one reports a provider that could not answer) when told to
    fail."""

    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.queries: list[str] = []

    async def __call__(self, text: str) -> Embedded:
        self.queries.append(text)
        if self.fails:
            return Embedded(vectors=None, calls=())
        usage = Usage(input_tokens=24, cached_input_tokens=0, output_tokens=0)
        call = usage.as_model_call(
            ComputePurpose.EMBEDDING, model_requested=EMBEDDING_MODEL, occurred_at=datetime.now(UTC)
        )
        return Embedded(vectors=(_stand_in_vector(text),), calls=(call,))


class Retrieval:
    """The retrieval hierarchy as a table from query to ranked passages, patched in over
    `retrieval.descend`. Records what was asked."""

    def __init__(self) -> None:
        self.table: dict[str, list[Passage]] = {}
        self.asked: list[str] = []
        self.eligible: dict[str, tuple[SourceKind, ...] | None] = {}
        """Which kinds of source each search was allowed to reach."""

        self.vectors: list[tuple[float, ...] | None] = []
        """The query vector each search ranked with, or `None` for a lexical-only search."""

    async def descend(
        self, registry: Any, *, request: Any, eligible: Any = None, **_: Any
    ) -> Grounding:
        self.asked.append(request.query)
        self.eligible[request.query] = eligible
        self.vectors.append(request.embedding)
        return Grounding(passages=tuple(self.table.get(request.query, [])))


async def build_world(database: Database, settings: AppSettings, **overrides: Any) -> World:
    """A student on Max with a thread, a credit service over `FakeBuckets`, and doubles."""
    from types import SimpleNamespace

    settings = settings.model_copy(
        update={
            "inference_model": CATALOGUED_CHAT_MODEL,
            "embedding_model": EMBEDDING_MODEL,
            "deep_research_batch_ceiling": 3,
            "agent_run_heartbeat_seconds": 0.05,
            **overrides,
        }
    )
    buckets = FakeBuckets()
    async with httpx2.AsyncClient() as http:
        stream = build_cost_ledger_stream(settings, http)
    service = CreditService(
        settings,
        buckets,  # type: ignore[arg-type]
        stream,
        database=database,
        overage_purchasable=False,
    )
    client = ScriptedClient()
    world = World(
        database=database,
        settings=settings,
        buckets=buckets,
        credits=service,
        client=client,
        structured=ScriptedStructured(client),
        admission=FakeAdmission(),
        stream=RecordingStream(),
        activity=RecordingStream(),
        notifications=RecordingStream(),
        notifier=RecordingNotifier(),
        knowledge=SimpleNamespace(
            registry=object(), budget=lambda: None, rung_ceiling=3, descent_seconds=1.0
        ),
    )
    async with database.session() as session:
        user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(user)
        await session.flush()
        await session.refresh(user)
        thread: Thread = await chat_service.create_thread(session, user.id)
        world.user = user
        world.thread_id = thread.id
    return world
