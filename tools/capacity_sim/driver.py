"""The load generator: students over real HTTP and Server-Sent Events.

Each simulated student holds a signed token (`identity.py`), opens a thread, sends turns to
`POST /v1/threads/{id}/messages` and follows each answer's SSE stream to its terminal event,
exactly as the web client does. Every timing a capacity question needs is taken on the client's
side of the wire, from the instant the request was sent:

- **response** — the HTTP response began (the API accepted the submission);
- **queued** — §20.3's `queued` event, the backend saying the turn is waiting for capacity;
- **first token** — the first `reasoning` or `delta` event, what a student sees as "it started";
- **end** — the terminal event (`done`, `error`, `stopped`, `withdrawn`) or a transport failure.

**No coordinated omission.** Latency is measured from when the turn was sent, and a session's
next turn waits for the previous answer only because a student would; open phases send on a
schedule that does not wait at all (`workload`).

Every turn carries a marker (`marked`) the provider process records on each call it serves, so a
turn's provider calls — router, answer, memory judge, title — are joined to it afterwards.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import IO, Any, Final

import httpx

from eulen.accounts.entitlements import MATRIX
from eulen.inference.tokens import count_text
from tools.capacity_sim.identity import SigningKey
from tools.capacity_sim.seed import Student
from tools.capacity_sim.workload import Mix, Phase, PhaseKind, Scenario

logger = logging.getLogger(__name__)

TERMINAL_EVENTS: Final = frozenset({"done", "error", "stopped", "withdrawn"})
TOKEN_EVENTS: Final = frozenset({"reasoning", "delta"})
COUNCIL_TERMINAL: Final = frozenset({"completed", "cancelled", "failed"})
COUNCIL_POLL_SECONDS: Final = 5.0
COUNCIL_TIERS: Final = frozenset(tier.value for tier, rights in MATRIX.items() if rights.council)
"""The plans §13's Council is open to, read from the product's own entitlement matrix."""
ARRIVAL_SPREAD_SECONDS: Final = 30.0
"""New closed-phase sessions start uniformly within this window of their phase's start."""
TURN_CEILING_SECONDS: Final = 6400.0
"""The longest the driver follows one turn before recording it as abandoned. Twice the longest
stream deadline a level carries (`inference_stream_deadline_seconds_by_level`, 3,200 s at `max`), so
the backend's own bound always fires first; a turn reaching this is itself a finding."""
PLATFORM_REQUEST_LIMIT_SECONDS: Final = 900.0
"""Railway's ceiling on one HTTP request that keeps sending bytes (`OPERATIONS.md`, Vendor plans).
Not enforced here — loopback has no such limit — but every turn that would have crossed it is
counted, because in production that student's stream would have been cut."""

QUESTIONS: Final = (
    "Explain how mitosis differs from meiosis and why the difference matters for inheritance.",
    "Walk me through solving a second-order linear differential equation with constant "
    "coefficients, using y'' - 3y' + 2y = 0 as the example.",
    "What are the main assumptions of ordinary least squares regression, and what happens to "
    "the estimates when each one is violated?",
    "Summarise the causes of the 2008 financial crisis for an exam answer of about 400 words.",
    "How does a TCP three-way handshake work, and what attack exploits it?",
    "Compare classical and operant conditioning with one study example of each.",
    "Derive the time complexity of merge sort and explain why it is stable.",
    "What is the difference between validity and reliability in research design?",
)
FILLER: Final = (
    "Section {n}. The committee reviewed the enrolment data for term {n} and noted that the "
    "attendance figures for the laboratory sessions diverged from the lecture figures by a margin "
    "that the previous report had not explained. "
)
CHARACTERS_PER_TOKEN: Final = 5.1
"""A first estimate of `FILLER`'s characters per backend token (5.08 to 5.21 across 10K to 240K
tokens, measured with `eulen.inference.tokens.count_text`). `large_document` corrects it with
one measurement of its own output, so the estimate only has to be close."""


def marked(text: str, nonce: str) -> str:
    return f"{text} [sim:{nonce}]"


DOCUMENT_REQUEST: Final = "Please summarise the key findings of this report:\n\n"


def _filler(characters: int) -> str:
    paragraphs: list[str] = []
    size = 0
    for n in itertools.count(1):
        paragraph = FILLER.format(n=n)
        paragraphs.append(paragraph)
        size += len(paragraph)
        if size >= characters:
            break
    return DOCUMENT_REQUEST + "".join(paragraphs)


def large_document(tokens: int) -> str:
    """A pasted document of `tokens` backend tokens (within a few percent), varied so no two
    paragraphs are identical.

    Sized in the unit §8.1's context budget is counted in: built from an estimate, measured with
    the backend's own tokenizer, and rebuilt once at the corrected length.
    """
    estimate = int(tokens * CHARACTERS_PER_TOKEN)
    measured = count_text(_filler(estimate))
    return _filler(int(estimate * tokens / max(measured, 1)))


@dataclass(slots=True)
class TurnRecord:
    """Everything the client observed about one turn, in seconds since the run began."""

    nonce: str
    session: int
    index: int
    phase: str
    tier: str
    kind: str
    large: bool
    prompt_characters: int
    sent: float
    response: float | None = None
    status: int | None = None
    queued: float | None = None
    queued_events: int = 0
    queued_payloads_empty: bool = True
    first_token: float | None = None
    first_delta: float | None = None
    end: float | None = None
    terminal: str | None = None
    error_code: str | None = None
    reasoning_events: int = 0
    delta_events: int = 0
    queued_after_token: bool = False
    detail: str | None = None


@dataclass(slots=True)
class Slot:
    """One concurrent-session place in a closed phase."""

    number: int
    leaving: bool = False


@dataclass(slots=True)
class StudentPool:
    """Students by tier, least-recently-used first; one session per student at a time."""

    idle: dict[str, deque[Student]] = field(default_factory=dict)
    fallbacks: int = 0

    @classmethod
    def of(cls, students: Sequence[Student]) -> StudentPool:
        pool = cls()
        for student in students:
            pool.idle.setdefault(student.tier, deque()).append(student)
        return pool

    def take(self, tier: str) -> Student:
        queue = self.idle.get(tier)
        if queue:
            return queue.popleft()
        for other in ("max", "pro", "plus", "idle"):
            if self.idle.get(other):
                self.fallbacks += 1
                return self.idle[other].popleft()
        raise RuntimeError("Every seeded student is in a session; seed more students.")

    def give_back(self, student: Student) -> None:
        self.idle.setdefault(student.tier, deque()).append(student)


class Recorder:
    """Writes each finished record as one JSON line the moment it finishes."""

    def __init__(self, path: Path) -> None:
        self._handle: IO[str] = path.open("a", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        self._handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


async def sse_events(response: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    """`(event, data)` pairs from an SSE body; comments and keep-alives are skipped."""
    event = "message"
    data: list[str] = []
    async for line in response.aiter_lines():
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


class Driver:
    """Plays a scenario's phases against the API replicas, in real time."""

    def __init__(
        self,
        scenario: Scenario,
        students: Sequence[Student],
        key: SigningKey,
        api_urls: Sequence[str],
        provider_url: str,
        run_dir: Path,
        seed: int,
        clock: Callable[[], float],
    ) -> None:
        self.scenario = scenario
        self.pool = StudentPool.of(students)
        self.key = key
        self.provider_url = provider_url
        self.rng = random.Random(seed)
        self.clock = clock
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=2000)
        timeout = httpx.Timeout(connect=30.0, read=300.0, write=60.0, pool=None)
        self.clients = [
            httpx.AsyncClient(base_url=url, limits=limits, timeout=timeout) for url in api_urls
        ]
        self._next_client = itertools.cycle(range(len(self.clients)))
        self.turns = Recorder(run_dir / "turns.jsonl")
        self.councils = Recorder(run_dir / "councils.jsonl")
        self.phases = Recorder(run_dir / "phases.jsonl")
        self.sessions = itertools.count(1)
        self.phase: Phase = scenario.phases[0]
        self.active_turns = 0
        self.active_sessions = 0
        self._tasks: set[asyncio.Task[None]] = set()
        self._slots: list[Slot] = []
        self._slot_numbers = itertools.count()

    # ------------------------------------------------------------------- phases ---

    async def run(self) -> None:
        try:
            for phase in self.scenario.phases:
                await self._enter(phase)
                if phase.kind is PhaseKind.CLOSED:
                    await self._closed(phase)
                else:
                    await self._open(phase)
            for slot in self._slots:
                slot.leaving = True
            self.phases.write({"phase": "drain", "start": self.clock()})
            await self._drain(self.scenario.drain_seconds)
            self.phases.write({"phase": "end", "start": self.clock()})
        finally:
            for client in self.clients:
                await client.aclose()
            self.turns.close()
            self.councils.close()
            self.phases.close()

    async def _enter(self, phase: Phase) -> None:
        self.phase = phase
        if phase.provider:
            async with httpx.AsyncClient(timeout=10.0) as control:
                response = await control.post(
                    f"{self.provider_url}/_sim/behaviour", json=dict(phase.provider)
                )
                response.raise_for_status()
        self.phases.write(
            {
                "phase": phase.name,
                "kind": phase.kind.value,
                "level": phase.level,
                "start": self.clock(),
                "seconds": phase.seconds,
                "warmup_seconds": phase.warmup_seconds,
                "provider": dict(phase.provider),
            }
        )

    async def _closed(self, phase: Phase) -> None:
        """Hold `phase.level` concurrent sessions for the phase.

        Going down, the most recently added places are given up and their students leave after
        the turn they are on; going up, new places start within `ARRIVAL_SPREAD_SECONDS`, so a
        burst is a burst and not one synchronised instant no real population produces.
        """
        target = round(phase.level)
        staying = [slot for slot in self._slots if not slot.leaving]
        for slot in staying[target:]:
            slot.leaving = True
        for _ in range(len(staying), target):
            slot = Slot(number=next(self._slot_numbers))
            self._slots.append(slot)
            self._spawn(self._occupy(slot, delay=self.rng.uniform(0, ARRIVAL_SPREAD_SECONDS)))
        self._slots = [slot for slot in self._slots if not slot.leaving]
        await asyncio.sleep(phase.seconds)

    async def _open(self, phase: Phase) -> None:
        ends = self.clock() + phase.seconds
        if phase.level <= 0:
            await asyncio.sleep(phase.seconds)
            return
        while True:
            wait = self.rng.expovariate(phase.level)
            if self.clock() + wait >= ends:
                await asyncio.sleep(max(ends - self.clock(), 0.0))
                return
            await asyncio.sleep(wait)
            self._spawn(self._session(turns=1, slot=None))

    async def _drain(self, seconds: float) -> None:
        deadline = self.clock() + seconds
        while self._tasks and self.clock() < deadline:
            await asyncio.sleep(1.0)
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _spawn(self, work: Any) -> None:
        task: asyncio.Task[None] = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("A simulated session raised", exc_info=error)

    async def _occupy(self, slot: Slot, *, delay: float) -> None:
        """One closed-phase place: sessions back to back until the place is given up."""
        await asyncio.sleep(delay)
        shape = self.scenario.shape
        while not slot.leaving:
            turns = min(shape.max_turns, self._geometric(shape.mean_turns))
            await self._session(turns=turns, slot=slot)

    def _geometric(self, mean: float) -> int:
        """A geometric number of turns, at least one, with the given mean."""
        if mean <= 1:
            return 1
        success = 1.0 / mean
        turns = 1
        while self.rng.random() > success:
            turns += 1
        return turns

    def _tier(self) -> str:
        shares = self.scenario.tier_shares
        return self.rng.choices(list(shares), weights=list(shares.values()))[0]

    # ------------------------------------------------------------------ sessions ---

    async def _session(self, *, turns: int, slot: Slot | None) -> None:
        mix: Mix = self.phase.mix
        large = self.rng.random() < mix.large_context_share
        student = self.pool.take("max" if large else self._tier())
        number = next(self.sessions)
        self.active_sessions += 1
        opened = False
        client = self.clients[next(self._next_client)]
        headers = {"Authorization": f"Bearer {self.key.token(student.subject, student.email)}"}
        try:
            if student.tier in COUNCIL_TIERS and self.rng.random() < mix.council_share:
                self._spawn(self._council(client, headers, student, number))
            created = await client.post("/v1/threads", headers=headers)
            if created.status_code != 201:
                self.turns.write(
                    asdict(self._failed_record(number, student, "thread", created.status_code))
                )
                return
            thread = created.json()["id"]
            opened = True
            for index in range(turns):
                content = self._content(large and index == 0)
                record = await self._turn(client, headers, thread, number, index, student, content)
                self.turns.write(asdict(record))
                if record.terminal != "done":
                    return
                last = index == turns - 1
                if last or (slot is not None and slot.leaving):
                    return
                await asyncio.sleep(
                    self.rng.expovariate(1.0 / self.scenario.shape.mean_think_seconds)
                )
        except httpx.HTTPError as error:
            logger.warning("Session %s ended on a transport error: %r", number, error)
            if not opened:
                failed = self._failed_record(number, student, "thread", None)
                failed.terminal = "transport_error"
                failed.detail = type(error).__name__
                self.turns.write(asdict(failed))
        finally:
            self.active_sessions -= 1
            self.pool.give_back(student)

    def _content(self, large: bool) -> tuple[str, bool, str]:
        nonce = f"{self.rng.getrandbits(64):016x}"
        if large:
            low, high = self.phase.mix.large_context_tokens
            text = large_document(self.rng.randint(low, high))
        else:
            text = self.rng.choice(QUESTIONS)
        return marked(text, nonce), large, nonce

    def _failed_record(
        self, session: int, student: Student, kind: str, status: int | None
    ) -> TurnRecord:
        """A session that ended before its first turn was sent: opening its thread failed."""
        now = self.clock()
        return TurnRecord(
            nonce="",
            session=session,
            index=-1,
            phase=self.phase.name,
            tier=student.tier,
            kind=kind,
            large=False,
            prompt_characters=0,
            sent=now,
            end=now,
            status=status,
            terminal="http_error",
        )

    async def _turn(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        thread: str,
        session: int,
        index: int,
        student: Student,
        content: tuple[str, bool, str],
    ) -> TurnRecord:
        text, large, nonce = content
        record = TurnRecord(
            nonce=nonce,
            session=session,
            index=index,
            phase=self.phase.name,
            tier=student.tier,
            kind="chat",
            large=large,
            prompt_characters=len(text),
            sent=self.clock(),
        )
        self.active_turns += 1
        try:
            async with asyncio.timeout(TURN_CEILING_SECONDS):
                await self._follow(client, headers, thread, text, record)
        except TimeoutError:
            record.terminal = "abandoned"
        except httpx.TimeoutException as error:
            record.terminal = "transport_timeout"
            record.detail = type(error).__name__
        except httpx.HTTPError as error:
            record.terminal = "transport_error"
            record.detail = type(error).__name__
        finally:
            self.active_turns -= 1
            if record.end is None:
                record.end = self.clock()
        return record

    async def _follow(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        thread: str,
        text: str,
        record: TurnRecord,
    ) -> None:
        async with client.stream(
            "POST", f"/v1/threads/{thread}/messages", headers=headers, json={"content": text}
        ) as response:
            record.response = self.clock()
            record.status = response.status_code
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", "replace")
                record.terminal = "http_error"
                record.detail = body[:300]
                record.end = self.clock()
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    record.error_code = str(json.loads(body)["error"]["code"])
                return
            async for event, data in sse_events(response):
                now = self.clock()
                if event in TOKEN_EVENTS:
                    if record.first_token is None:
                        record.first_token = now
                    if event == "delta":
                        record.delta_events += 1
                        if record.first_delta is None:
                            record.first_delta = now
                    else:
                        record.reasoning_events += 1
                elif event == "queued":
                    record.queued_events += 1
                    if record.queued is None:
                        record.queued = now
                    if record.first_token is not None:
                        record.queued_after_token = True
                    if data.strip() not in ("", "{}"):
                        record.queued_payloads_empty = False
                elif event in TERMINAL_EVENTS:
                    record.terminal = event
                    record.end = now
                    if event == "error":
                        with contextlib.suppress(ValueError, TypeError):
                            record.error_code = str(json.loads(data).get("code"))
                    return
        record.terminal = "stream_ended"

    async def _council(
        self, client: httpx.AsyncClient, headers: dict[str, str], student: Student, session: int
    ) -> None:
        nonce = f"{self.rng.getrandbits(64):016x}"
        entry: dict[str, Any] = {
            "nonce": nonce,
            "session": session,
            "tier": student.tier,
            "phase": self.phase.name,
            "sent": self.clock(),
        }
        try:
            # Council is asked in a thread (founder, 2026-12-15), as a new chat asks it: the
            # thread first, then the question in it.
            opened = await client.post("/v1/threads", headers=headers)
            if opened.status_code != 201:
                entry.update(
                    status_code=opened.status_code,
                    end=self.clock(),
                    outcome="http_error",
                    detail=opened.text[:300],
                )
                return
            started = await client.post(
                f"/v1/threads/{opened.json()['id']}/council",
                headers=headers,
                json={"question": marked(self.rng.choice(QUESTIONS), nonce)},
            )
            entry["status_code"] = started.status_code
            if started.status_code != 200:
                entry.update(end=self.clock(), outcome="http_error", detail=started.text[:300])
                return
            identifier = started.json()["id"]
            async with asyncio.timeout(TURN_CEILING_SECONDS):
                while True:
                    await asyncio.sleep(COUNCIL_POLL_SECONDS)
                    read = await client.get(f"/v1/council/sessions/{identifier}", headers=headers)
                    if read.status_code != 200:
                        continue
                    status = str(read.json()["status"])
                    if status in COUNCIL_TERMINAL:
                        entry.update(end=self.clock(), outcome=status)
                        return
        except TimeoutError:
            entry.update(end=self.clock(), outcome="abandoned")
        except httpx.HTTPError as error:
            entry.update(end=self.clock(), outcome="transport_error", detail=type(error).__name__)
        finally:
            self.councils.write(entry)


def run_clock() -> Callable[[], float]:
    started = time.monotonic()
    return lambda: time.monotonic() - started


__all__ = [
    "CHARACTERS_PER_TOKEN",
    "PLATFORM_REQUEST_LIMIT_SECONDS",
    "QUESTIONS",
    "TURN_CEILING_SECONDS",
    "Driver",
    "Recorder",
    "StudentPool",
    "TurnRecord",
    "large_document",
    "marked",
    "run_clock",
    "sse_events",
]
