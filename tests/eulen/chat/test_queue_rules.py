"""What the conductor decides about a thread's queue (§7.9, §18.5): which waiting message starts,
which goes on waiting, which is refused, and who is told what.

`test_turn_queue.py` drives the whole queue against a real database. These hold the decisions
alone, in the states a real run reaches only by filling a usage window or losing a worker at the
right instant: the queue, its authors' accounts and the thread's rows are stated here.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from fastapi import FastAPI, status
from pydantic import ValidationError
from redis.exceptions import RedisError

from eulen.accounts import consent, errors
from eulen.accounts.credits import Admission, Budget, Refusal, Usage
from eulen.accounts.dependencies import require_credit_consumption
from eulen.accounts.ledger import Purpose, Reservation
from eulen.accounts.metering import Action, Pool
from eulen.accounts.models import User
from eulen.chat import conductor, router, schemas, service
from eulen.chat.models import (
    Generation,
    GenerationStatus,
    Message,
    MessageRole,
    Thread,
    TurnRequest,
    TurnRequestKind,
    TurnRequestMode,
    TurnRequestStatus,
)
from eulen.chat.runtime import ChatRuntime
from eulen.chat.turn import Opened

AUTHOR, OTHER = uuid.uuid4(), uuid.uuid4()
NOW = datetime.now(UTC)
RESET = NOW + timedelta(hours=5)

NOTHING_LEFT = Usage(
    general=Budget(Pool.GENERAL, Decimal(0), Decimal(0), Decimal(10), Decimal(50)),
    web_search=Budget(Pool.WEB_SEARCH, Decimal(0), Decimal(0), Decimal(10), Decimal(50)),
    overage_credits=Decimal(0),
)


class Queue:
    """One thread's queue with everything the conductor asks about it: its database, its
    authors' accounts, the runner, the broker and Redis."""

    def __init__(self) -> None:
        self.thread = Thread(id=uuid.uuid4(), user_id=AUTHOR)
        self.requests: list[TurnRequest] = []
        self.rows: dict[uuid.UUID, Any] = {
            self.thread.id: self.thread,
            AUTHOR: User(id=AUTHOR, auto_resume=True),
            OTHER: User(id=OTHER, auto_resume=True),
        }
        self.refusals: dict[uuid.UUID, Refusal] = {}
        """Why an author's account refuses a message now, where it does."""
        self.readable = True
        self.unagreed: set[uuid.UUID] = set()
        """Authors who have not accepted the texts in force (§5.7)."""

        self.held: list[uuid.UUID] = []
        """Whose credits were asked for."""
        self.opened: list[dict[str, Any]] = []
        self.jobs: list[tuple[str, str]] = []
        self.published: list[uuid.UUID] = []
        self.steps: list[str] = []
        """What a submission did, in order."""
        self.redis_keys: dict[str, str] = {}
        self.redis_reachable = True

    # ------------------------------------------------------------------ its rows ---

    def waiting(self, author: uuid.UUID = AUTHOR, **fields: Any) -> TurnRequest:
        request = TurnRequest(
            **{
                "id": uuid.uuid4(),
                "thread_id": self.thread.id,
                "author_user_id": author,
                "kind": TurnRequestKind.SEND,
                "mode": TurnRequestMode.QUEUE,
                "status": TurnRequestStatus.PENDING,
                "content": "What is mitosis?",
                "skills": [],
                "created_at": NOW,
            }
            | fields
        )
        self.requests.append(request)
        self.rows[request.id] = request
        return request

    def message(self, role: MessageRole = MessageRole.USER, **fields: Any) -> Message:
        message = Message(
            id=uuid.uuid4(), thread_id=self.thread.id, role=role, content="Said", **fields
        )
        self.rows[message.id] = message
        return message

    def in_state(self, state: TurnRequestStatus) -> list[TurnRequest]:
        return [request for request in self.requests if request.status is state]

    # ------------------------------------------------------------------ database ---

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Queue]:
        yield self
        self.steps.append("committed")

    async def get(self, _model: object, identifier: uuid.UUID) -> Any:
        return self.rows.get(identifier)

    async def get_one(self, _model: object, identifier: uuid.UUID) -> Any:
        return self.rows[identifier]

    def add(self, request: TurnRequest) -> None:
        request.id = uuid.uuid4()
        self.requests.append(request)

    async def flush(self) -> None:
        return None

    async def refresh(self, _row: object) -> None:
        return None

    def expunge(self, _row: object) -> None:
        return None

    # ------------------------------------------------------------------- account ---

    def _admission(self, author: uuid.UUID) -> Admission:
        refusal = self.refusals.get(author)
        if refusal is not None:
            return Admission(
                reservation=None,
                refusal=refusal,
                usage=NOTHING_LEFT,
                reset_at=RESET if refusal is Refusal.WINDOW_EXHAUSTED else None,
            )
        reservation = Reservation(
            id=uuid.uuid4(),
            user_id=author,
            action=Action.REASONING_MESSAGE,
            pool=Pool.GENERAL,
            from_overage=False,
        )
        return Admission(reservation=reservation, refusal=None, usage=NOTHING_LEFT)

    async def message_refusal(
        self, _session: object, author: uuid.UUID, **_: object
    ) -> Admission | None:
        return self._admission(author) if author in self.refusals else None

    async def reserve(self, author: uuid.UUID, **_: object) -> Admission:
        self.held.append(author)
        return self._admission(author)

    # -------------------------------------------------------------------- runner ---

    def level_of(self, _user: User, _subscription: object, *, asked: str | None = None) -> str:
        return "medium"

    def answer_room(self, _level: str, _at: datetime) -> Decimal:
        return Decimal(0)

    async def ensure_fits(self, _user: User, _content: str) -> None:
        return None

    async def open_turn(self, _session: object, **turn: Any) -> Opened:
        self.opened.append(turn)
        return Opened(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())

    # ---------------------------------------------------------- broker and Redis ---

    async def enqueue_job(self, name: str, argument: str, **_: object) -> None:
        self.jobs.append((name, argument))

    async def set(self, key: str, value: str, **_: object) -> None:
        self.steps.append("redis")
        if not self.redis_reachable:
            raise RedisError("not answering")
        self.redis_keys[key] = value

    async def delete(self, key: str) -> None:
        self.redis_keys.pop(key, None)

    async def exists(self, key: str) -> int:
        return int(key in self.redis_keys)

    @property
    def runtime(self) -> ChatRuntime:
        settings = SimpleNamespace(
            turn_queue_max_pending_per_thread=20,
            turn_queue_max_pending_per_author=5,
            turn_heartbeat_seconds=5.0,
            turn_stall_seconds=30.0,
            turn_pickup_grace_seconds=60.0,
            follow_ups_enabled=True,
        )
        return cast(
            ChatRuntime,
            SimpleNamespace(
                database=self,
                metered=SimpleNamespace(credits=self),
                runner=self,
                queue=self,
                queue_of=lambda _job: "interactive",
                redis=SimpleNamespace(client=self),
                activity=self,
                settings=settings,
            ),
        )

    async def advance(self) -> tuple[conductor.Started | None, dict[uuid.UUID, errors.ApiError]]:
        """What the end of a turn does, or the sweep."""
        return await conductor._advance(self.runtime, cast(Any, self), self.thread)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Queue:
    thread = Queue()

    async def running(*_: object) -> TurnRequest | None:
        return next(iter(thread.in_state(TurnRequestStatus.RUNNING)), None)

    async def pending(*_: object) -> list[TurnRequest]:
        return thread.in_state(TurnRequestStatus.PENDING)

    async def pending_request(_session: object, identifier: uuid.UUID) -> tuple[Any, Thread]:
        return thread.rows[identifier], thread.thread

    async def subscription(_session: object, user_id: uuid.UUID) -> uuid.UUID:
        return user_id

    async def admitted(*_: object, **__: object) -> Thread:
        if not thread.readable:
            raise errors.not_found()
        return thread.thread

    async def none(*_: object, **__: object) -> None:
        return None

    async def no_files(*_: object) -> list[uuid.UUID]:
        return []

    async def exchange(*_: object) -> tuple[uuid.UUID, uuid.UUID]:
        return AUTHOR, OTHER

    async def published(_database: object, _activity: object, thread_id: uuid.UUID) -> None:
        thread.published.append(thread_id)

    async def standing(_session: object, user_id: uuid.UUID) -> consent.Standing:
        version = None if user_id in thread.unagreed else consent.VERSION
        return consent.Standing(accepted_version=version, accepted_at=None)

    monkeypatch.setattr(consent, "standing", standing)
    monkeypatch.setattr(conductor, "_running", running)
    monkeypatch.setattr(conductor, "_pending", pending)
    monkeypatch.setattr(conductor, "_pending_request", pending_request)
    monkeypatch.setattr(conductor, "_attachments_of", no_files)
    monkeypatch.setattr(conductor, "_exchange_of", exchange)
    monkeypatch.setattr(conductor, "resolve_subscription", subscription)
    monkeypatch.setattr(
        conductor, "entitlements_for", lambda _plan: SimpleNamespace(study_group_membership=True)
    )
    monkeypatch.setattr(conductor, "publish_turns", published)
    monkeypatch.setattr(service, "hold", none)
    monkeypatch.setattr(service, "postable", admitted)
    monkeypatch.setattr(service, "readable", admitted)
    monkeypatch.setattr(service, "thread_for_participant", none)
    return thread


# ------------------------------------------------------------------- what may start ---


async def test_a_message_waiting_for_its_window_starts_when_there_is_room(queue: Queue) -> None:
    """At the window's reset or before it: a new plan, bought credits or a returned hold makes
    room sooner. Until there is some the account is asked, never told to hold anything."""
    waiting = queue.waiting(resume_at=RESET)
    queue.refusals[AUTHOR] = Refusal.WINDOW_EXHAUSTED

    assert await queue.advance() == (None, {})
    assert (waiting.status, waiting.resume_at) == (TurnRequestStatus.PENDING, RESET)
    assert queue.held == []

    queue.refusals.clear()
    started, refused = await queue.advance()

    assert started is not None and started.request_id == waiting.id
    assert refused == {}
    assert (waiting.status, waiting.resume_at) == (TurnRequestStatus.RUNNING, None)
    assert queue.held == [AUTHOR]


async def test_a_queued_message_waits_while_its_author_has_too_many_actions_running(
    queue: Queue,
) -> None:
    """One of them ends by itself, so the message is kept, its author's later ones wait behind
    it, and the rest of the group goes ahead."""
    first, second = queue.waiting(), queue.waiting()
    another = queue.waiting(OTHER)
    queue.refusals[AUTHOR] = Refusal.TOO_MANY_ACTIONS

    started, refused = await queue.advance()

    assert started is not None and started.request_id == another.id
    assert refused == {}
    assert queue.in_state(TurnRequestStatus.PENDING) == [first, second]


async def test_a_queued_message_waits_until_its_author_accepts_the_texts_in_force(
    queue: Queue,
) -> None:
    """§5.7. It keeps its place, the rest of the group goes ahead, and nothing is spent on it."""
    waiting, another = queue.waiting(), queue.waiting(OTHER)
    queue.unagreed.add(AUTHOR)

    started, refused = await queue.advance()

    assert started is not None and started.request_id == another.id
    assert refused == {}
    assert (waiting.status, queue.held) == (TurnRequestStatus.PENDING, [OTHER])

    another.status = TurnRequestStatus.DONE
    queue.unagreed.clear()
    started, _ = await queue.advance()
    assert started is not None and started.request_id == waiting.id


@pytest.mark.parametrize("field", ["suspended_at", "closed_at"])
async def test_a_queued_message_of_an_account_shut_out_is_dropped(queue: Queue, field: str) -> None:
    """§5.8. Kept, it would be answered, and in a group shown to the others, once the account was
    opened again."""
    waiting, another = queue.waiting(), queue.waiting(OTHER)
    setattr(queue.rows[AUTHOR], field, NOW)

    started, refused = await queue.advance()

    assert started is not None and started.request_id == another.id
    assert refused[waiting.id].code is errors.ErrorCode.NOT_FOUND
    assert waiting.status is not TurnRequestStatus.PENDING
    assert queue.held == [OTHER]


async def test_a_message_sent_with_too_many_actions_running_is_refused_at_once(
    queue: Queue,
) -> None:
    """Its author is there to be told, and can send it again."""
    queue.refusals[AUTHOR] = Refusal.TOO_MANY_ACTIONS

    submitted = await _submit(queue)

    assert submitted.refused is not None
    assert submitted.refused.code is errors.ErrorCode.TOO_MANY_ACTIONS
    assert queue.in_state(TurnRequestStatus.PENDING) == []


async def test_a_question_reworded_beneath_a_deleted_message_is_still_answered(
    queue: Queue,
) -> None:
    """A deleted message keeps its place in the tree (§7.4), so what follows it still attaches
    there. The one being reworded must still be shown."""
    above = queue.message(MessageRole.ASSISTANT, deleted_at=NOW)
    reworded = queue.message(parent_message_id=above.id)
    beneath: dict[str, Any] = {
        "kind": TurnRequestKind.EDIT,
        "source_message_id": reworded.id,
        "parent_message_id": above.id,
    }
    queue.waiting(**beneath)

    started, _ = await queue.advance()

    assert started is not None
    assert [turn["parent"] for turn in queue.opened] == [above]

    queue.requests.clear()
    reworded.deleted_at = NOW
    gone = queue.waiting(**beneath)
    started, refused = await queue.advance()

    assert started is None
    assert refused[gone.id].code is errors.ErrorCode.NOT_FOUND


async def test_the_sweep_announces_a_waiting_message_only_when_something_changed(
    queue: Queue,
) -> None:
    """It asks every minute, and a message can wait for days."""
    queue.waiting(resume_at=RESET)
    queue.refusals[AUTHOR] = Refusal.WINDOW_EXHAUSTED

    assert not await conductor.resume(queue.runtime, queue.thread.id)
    assert queue.published == []

    queue.refusals.clear()

    assert await conductor.resume(queue.runtime, queue.thread.id)
    assert queue.published == [queue.thread.id]


# ----------------------------------------------------------------- who is told what ---


async def test_only_its_author_is_told_what_a_refused_message_had_left_to_spend(
    queue: Queue,
) -> None:
    refused = queue.waiting(
        status=TurnRequestStatus.REFUSED,
        refusal={"code": "window_exhausted", "details": {"remaining_5h": "0.4"}},
    )

    async def told(reader: uuid.UUID | None) -> tuple[str, dict[str, Any] | None]:
        described = await conductor.describe(cast(Any, queue), refused, None, reader=reader)
        refusal = described.refusal
        assert refusal is not None
        return refusal.code, refusal.details

    assert await told(AUTHOR) == ("window_exhausted", {"remaining_5h": "0.4"})
    assert await told(OTHER) == await told(None) == ("window_exhausted", None)


async def test_an_author_takes_back_a_waiting_message_whatever_became_of_their_access(
    queue: Queue,
) -> None:
    """Taking one's own words back is never gated (§16.5.1); moderating somebody else's needs
    the thread to be theirs to read."""
    queue.readable = False
    waiting = queue.waiting()

    with pytest.raises(errors.ApiError) as refused:
        await conductor.withdraw(
            queue.runtime, request_id=waiting.id, user=User(id=OTHER), entitled=True
        )
    assert refused.value.code is errors.ErrorCode.NOT_FOUND
    assert queue.in_state(TurnRequestStatus.PENDING) == [waiting]

    await conductor.withdraw(
        queue.runtime, request_id=waiting.id, user=User(id=AUTHOR), entitled=False
    )
    assert queue.in_state(TurnRequestStatus.WITHDRAWN) == [waiting]


# --------------------------------------------------------------------- submitting ---


async def _submit(
    queue: Queue, *, mode: TurnRequestMode = TurnRequestMode.QUEUE, key: str | None = None
) -> conductor.Submitted:
    return await conductor.submit(
        queue.runtime,
        user=queue.rows[AUTHOR],
        entitled=True,
        thread_id=queue.thread.id,
        kind=TurnRequestKind.SEND,
        mode=mode,
        content="And meiosis?",
        source=None,
        scope=None,
        idempotency_key=key,
    )


async def test_a_repeated_key_is_looked_up_under_its_own_lock(
    queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key is its author's and a thread's lock is one thread's, so the same key sent to two
    threads at once is serialised by a lock on the key, taken before the lookup."""
    earlier = queue.waiting(idempotency_key="retry-1")

    async def lock(_session: object, *parts: str) -> None:
        queue.steps.append(f"locked {parts}")

    async def looked_up(*_: object) -> Any:
        queue.steps.append("looked up")
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: earlier))

    monkeypatch.setattr(conductor, "lock_content_address", lock)
    monkeypatch.setattr(queue, "execute", looked_up, raising=False)

    submitted = await _submit(queue, key="retry-1")

    assert submitted.request_id == earlier.id
    assert queue.steps[:2] == [f"locked {(str(AUTHOR), 'retry-1')}", "looked up"]


async def test_a_steer_that_cannot_reach_the_running_turn_is_not_kept(queue: Queue) -> None:
    """Kept, it would wait behind the very answer it was sent to stop, and its retry under the
    same key would be answered as already done."""
    queue.waiting(status=TurnRequestStatus.RUNNING, generation_id=uuid.uuid4())
    queue.redis_reachable = False

    with pytest.raises(RedisError):
        await _submit(queue, mode=TurnRequestMode.STEER)

    assert queue.steps == ["redis"]


def test_a_message_needs_something_in_it_to_see() -> None:
    """Direction marks alone, which a keyboard or a paste leaves behind, would be charged as a
    question that asks nothing. Among words they are part of what was written, and are kept."""
    written = "\u200fما هو الانقسام المتساوي (mitosis)\u200f؟"

    assert schemas.TurnRequest(content=written).content == written
    for nothing in ("\u200f", "\ufeff\u200b", "\u2066 \u2069"):
        with pytest.raises(ValidationError):
            schemas.TurnRequest(content=nothing)


async def test_a_key_longer_than_one_can_be_is_a_validation_error() -> None:
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[require_credit_consumption] = lambda: None

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://eulen.test"
    ) as api:
        refused = await api.post(
            f"/v1/threads/{uuid.uuid4()}/messages",
            json={"content": "What is mitosis?"},
            headers={"Idempotency-Key": "k" * 256},
        )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# ------------------------------------------------------------------ ending a turn ---


@pytest.fixture
def answered(queue: Queue, monkeypatch: pytest.MonkeyPatch) -> Generation:
    """A turn whose answer is written and whose submission is still open."""
    asked = queue.message()
    answer = queue.message(MessageRole.ASSISTANT, parent_message_id=asked.id)
    generation = Generation(
        id=uuid.uuid4(),
        message_id=answer.id,
        user_id=AUTHOR,
        status=GenerationStatus.COMPLETE,
        purpose=Purpose.CHAT,
        created_at=NOW,
    )
    queue.rows[generation.id] = generation
    request = queue.waiting(status=TurnRequestStatus.RUNNING, generation_id=generation.id)

    async def found(*_: object) -> Any:
        one = SimpleNamespace(first=lambda: queue.thread.id, all=lambda: [])
        return SimpleNamespace(
            scalars=lambda: one,
            scalar_one=lambda: request,
            all=lambda: [(queue.thread.id, generation.id, generation.status, NOW)],
        )

    monkeypatch.setattr(queue, "execute", found, raising=False)
    return generation


async def test_what_follows_an_answer_is_dispatched_once_however_often_its_turn_is_closed(
    queue: Queue, answered: Generation
) -> None:
    """The worker and the sweep can both arrive. Each job is a paid call, about this answer."""
    await conductor.conclude(queue.runtime, answered.id)
    await conductor.conclude(queue.runtime, answered.id)

    assert [name for name, _ in queue.jobs] == [
        "extract_memory",
        "maintain_work_record",
        "generate_title",
        "record_activity",
        "generate_follow_ups",
    ]
    assert dict(queue.jobs)["generate_title"] == str(answered.message_id)


async def test_the_sweep_leaves_an_ended_turn_to_a_worker_that_still_beats(
    queue: Queue, answered: Generation
) -> None:
    """It ends before its action is settled, and the next turn must not start beside that."""
    queue.redis_keys[conductor._heartbeat_key(answered.id)] = "1"

    assert await conductor.sweep(queue.runtime, NOW) == 0
    assert len(queue.in_state(TurnRequestStatus.RUNNING)) == 1

    queue.redis_keys.clear()

    assert await conductor.sweep(queue.runtime, NOW) == 1
    assert len(queue.in_state(TurnRequestStatus.DONE)) == 1


async def test_a_thread_the_sweep_cannot_repair_keeps_no_other_waiting(
    queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, waiting = uuid.uuid4(), uuid.uuid4()
    resumed: list[uuid.UUID] = []

    async def found(*_: object) -> Any:
        return SimpleNamespace(
            all=lambda: [], scalars=lambda: SimpleNamespace(all=lambda: [broken, waiting])
        )

    async def resume(_runtime: object, thread_id: uuid.UUID) -> bool:
        if thread_id == broken:
            raise LookupError("Its next message cannot be opened")
        resumed.append(thread_id)
        return True

    monkeypatch.setattr(queue, "execute", found, raising=False)
    monkeypatch.setattr(conductor, "resume", resume)

    assert await conductor.sweep(queue.runtime, NOW) == 1
    assert resumed == [waiting]


async def test_a_job_delivered_twice_leaves_the_running_workers_heartbeat(
    queue: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it the sweep would close the turn the first worker is still writing."""
    generation_id = uuid.uuid4()

    async def claimed_already(*_: object) -> Any:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))

    monkeypatch.setattr(queue, "execute", claimed_already, raising=False)

    assert await conductor.execute(queue.runtime, generation_id) == "not_queued"
    assert conductor._heartbeat_key(generation_id) in queue.redis_keys
