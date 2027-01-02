"""The Eulen Kit driven by the protocols' own clients (§16.7).

`openai` and `anthropic` speak to the real application over an ASGI transport, with a real key. What
is stood in for is only what is outside the process: the provider, answered per purpose; the broker,
which runs the worker's own jobs on this loop; and the bucket. So a test sees what a developer's
program would see, and the workflows behind it are the ones that ship.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import anthropic
import httpx2
import openai
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from config.base import AppSettings
from eulen.accounts.ledger import Purpose
from eulen.accounts.metering import CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import Subscription, Tier
from eulen.agent import jobs as agent_jobs
from eulen.agent.jobs import RUN_COUNCIL, RUN_DEEP_RESEARCH
from eulen.chat.attachment_router import INGEST_ATTACHMENT_JOB
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.chat.runtime import STATE_ATTRIBUTE as CHAT
from eulen.chat.runtime import ChatRuntime
from eulen.data.objects import sha256_digest
from eulen.inference.client import PURPOSE_HEADER, InferenceError
from eulen.knowledge import corpus
from eulen.knowledge.external.pacing import KNOWN_VENDORS
from eulen.knowledge.models import DocumentKind
from eulen.worker import queue_of
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import Provider, runtime_of, signed_in_fresh
from tests.eulen.agent.conftest import answer as completion
from tests.eulen.agent.conftest import install as install_agent
from tests.eulen.chat.conftest import NO_RETRIEVAL, InlineQueue, sse_frame
from tests.eulen.chat.conftest import install as install_chat
from tests.eulen.inference.conftest import chunk_payload, usage_payload
from tests.eulen.workspace.conftest import install_provider

Subscribe = Callable[..., Awaitable[Subscription]]
TOKEN = "kit-owner"


class Bucket:
    """The attachment bucket, in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def is_configured(self) -> bool:
        return True

    async def exists(self, key: str) -> bool:
        return key in self.objects

    async def put(self, prefix: Any, data: bytes, *, content_type: str) -> str:
        key = f"{prefix.value}{sha256_digest(data)}"
        self.objects[key] = data
        return key

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def __getattr__(self, name: str) -> Any:
        async def signed(*_args: Any, **_kwargs: Any) -> str:
            return "https://bucket.test/signed"

        if name.startswith("presigned"):
            return signed
        raise AttributeError(name)


class Worker(InlineQueue):
    """The broker, whose jobs run here: a turn, a run, a session, and the reading of a text file."""

    def __init__(self, app: FastAPI, bucket: Bucket) -> None:
        super().__init__(app)
        self._bucket = bucket
        self._waiting: list[Callable[[], Awaitable[None]]] | None = None

    def hold(self) -> None:
        """Keep what is queued from now on, as a broker does whose workers are all busy."""
        self._waiting = []

    async def release(self) -> None:
        """Hand over everything that waited."""
        waited, self._waiting = self._waiting, None
        assert waited, "nothing was queued"
        for start in waited:
            await start()

    async def enqueue_job(
        self,
        name: str,
        *arguments: str,
        _queue_name: str,
        _job_id: str | None = None,
        **keywords: object,
    ) -> None:
        if self._waiting is not None:
            self._waiting.append(
                functools.partial(
                    self.enqueue_job,
                    name,
                    *arguments,
                    _queue_name=_queue_name,
                    _job_id=_job_id,
                    **keywords,
                )
            )
            return
        work = {
            RUN_DEEP_RESEARCH: agent_jobs.run_deep_research,
            RUN_COUNCIL: agent_jobs.run_council,
        }.get(name)
        if name == INGEST_ATTACHMENT_JOB:
            self._start(self._read(uuid.UUID(str(arguments[0]))))
        elif work is not None:
            runtime = runtime_of(self._app)
            context = {agent_jobs.CONTEXT_AGENT: runtime, "job_try": runtime.max_tries}
            self._start(self._tried(work(context, arguments[0])))
        else:
            await super().enqueue_job(
                name, *arguments, _queue_name=_queue_name, _job_id=_job_id, **keywords
            )

    @staticmethod
    async def _tried(work: Any) -> None:
        """A last attempt that fails closes its run and raises, for the real worker to record."""
        with contextlib.suppress(InferenceError):
            await work

    @staticmethod
    def _start(work: Any) -> None:
        task = asyncio.create_task(work)
        InlineQueue.running.add(task)
        task.add_done_callback(InlineQueue._finished)

    async def _read(self, identifier: uuid.UUID) -> None:
        runtime: ChatRuntime = getattr(self._app.state, CHAT)
        for _ in range(200):
            async with runtime.database.session() as session:
                row = await session.get(Attachment, identifier)
            if row is not None and row.storage_key in self._bucket.objects:
                break
            await asyncio.sleep(0.02)
        async with runtime.database.session() as session:
            row = await session.get(Attachment, identifier, with_for_update=True)
            if row is None:
                return  # deleted before it was read
            text = self._bucket.objects[row.storage_key].decode("utf-8", "replace")
            if "UNREADABLE" in text:
                row.ingest_status = IngestStatus.FAILED
                return
            document = await corpus.add_document(
                session,
                kind=DocumentKind.USER_UPLOAD,
                title=row.filename,
                language="en",
                licence_cleared_at=None,
                owner_user_id=row.owner_user_id,
                document_id=row.id,
            )
            await corpus.add_chunk(
                session,
                document,
                body=text,
                order_index=0,
                english_configuration="english",
                arabic_configuration="arabic",
            )
            row.ingest_status = IngestStatus.READY


@dataclass
class Model(Provider):
    """The provider: a streamed answer for a turn, and a scripted one for every other purpose."""

    words: Sequence[str] = ("Mitosis is how ", "one cell becomes two.")
    thought: Sequence[str] = ("The phases first.",)
    finish: str = "stop"
    refuses: bool = False
    breaks: bool = False
    looks_up: bool = False
    """Whether a turn looks for passages first, as one whose question could not be sorted does."""

    gate: asyncio.Event | None = None
    """Holds the answer after its words until it is set."""

    held: bool = False
    streamed: list[dict[str, Any]] = field(default_factory=list)

    async def respond(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            if not self.looks_up and request.headers.get(PURPOSE_HEADER) == Purpose.ROUTER.value:
                return httpx2.Response(200, json=completion(NO_RETRIEVAL.model_dump_json()))
            return await Provider.respond(self, request)
        self.streamed.append(body)
        if self.refuses:
            return httpx2.Response(503, json={"error": "unavailable"})

        async def content() -> AsyncIterator[bytes]:
            for text in self.thought:
                yield sse_frame(chunk_payload(delta={"reasoning_content": text}))
            for text in self.words:
                yield sse_frame(chunk_payload(delta={"content": text}))
                await asyncio.sleep(0.15)
            if self.gate is not None:
                self.held = True
                await self.gate.wait()
            if self.breaks:
                raise httpx2.ReadError("the connection dropped")
            yield sse_frame(chunk_payload(delta={}, finish_reason=self.finish))
            usage = usage_payload(prompt_tokens=120, completion_tokens=9)
            yield sse_frame(chunk_payload(usage=usage))
            yield b"data: [DONE]\n\n"

        return httpx2.Response(
            200, content=content(), headers={"content-type": "text/event-stream"}
        )


@dataclass
class Kit:
    """One account's key, and the clients that use it."""

    app: FastAPI
    user_id: uuid.UUID
    key_id: uuid.UUID
    secret: str
    model: Model
    http: httpx2.AsyncClient
    bucket: Bucket
    worker: Worker

    @property
    def openai(self) -> openai.AsyncOpenAI:
        return openai.AsyncOpenAI(
            api_key=self.secret,
            base_url="http://kit/kit/v1",
            http_client=self.http,
            max_retries=0,
        )

    @property
    def anthropic(self) -> anthropic.AsyncAnthropic:
        return anthropic.AsyncAnthropic(
            api_key=self.secret, base_url="http://kit/kit", http_client=self.http, max_retries=0
        )

    @property
    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.secret}"}

    @property
    def runtime(self) -> ChatRuntime:
        runtime = getattr(self.app.state, CHAT)
        assert isinstance(runtime, ChatRuntime)
        return runtime


class Caller:
    """A program whose connection is its own to close, as no HTTP client here can: one that gave
    up, or whose network went."""

    def __init__(
        self, kit: Kit, path: str, body: dict[str, Any], *, idempotency_key: str | None = None
    ) -> None:
        raw = json.dumps(body).encode()
        self._left = asyncio.Event()
        self._received = [{"type": "http.request", "body": raw, "more_body": False}]
        self.sent: list[dict[str, Any]] = []
        headers = [
            (b"authorization", f"Bearer {kit.secret}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode()),
        ]
        if idempotency_key is not None:
            headers.append((b"idempotency-key", idempotency_key.encode()))
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("testclient", 1),
            "server": ("kit", 80),
        }
        self._served = asyncio.create_task(kit.app(scope, self._receive, self._send))

    async def _receive(self) -> dict[str, Any]:
        if self._received:
            return self._received.pop()
        await self._left.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: Any) -> None:
        if self._left.is_set():
            raise OSError("the client has gone")
        self.sent.append(message)

    async def leave(self) -> None:
        """Go, and wait until the application has dealt with it."""
        self._left.set()
        await asyncio.wait({self._served}, timeout=20)
        assert self._served.done()


async def admitted(kit: Kit) -> list[uuid.UUID]:
    """The reservation of each action still counted as running."""
    async with kit.runtime.database.session() as session:
        return list(
            await session.scalars(
                select(CreditLedgerEntry.reservation_id).where(
                    CreditLedgerEntry.status == LedgerStatus.RESERVED
                )
            )
        )


@pytest.fixture
def api_settings(api_settings: AppSettings) -> AppSettings:
    """The suite's settings, with every outbound retrieval vendor off and a short research run."""
    return api_settings.model_copy(
        update={
            "disabled_retrieval_providers": tuple(sorted(KNOWN_VENDORS)),
            "deep_research_batch_ceiling": 2,
        }
    )


@pytest.fixture
async def api_app(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    yield api_app
    await InlineQueue.settle()


@pytest.fixture
def model() -> Model:
    return Model()


@pytest.fixture
async def kit_for(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Subscribe,
    model: Model,
) -> AsyncIterator[Callable[..., Awaitable[Kit]]]:
    """An account on a plan, a key of its own, and the application answered by `model`."""
    bucket = Bucket()
    worker = Worker(api_app, bucket)
    chat = install_chat(api_app, model.respond)
    stood_in: dict[str, Any] = {"queue": worker, "storage": bucket, "queue_of": queue_of}
    setattr(api_app.state, CHAT, replace(chat, **stood_in))
    install_agent(api_app, model, queue=worker, queue_of=queue_of)
    install_provider(api_app, model)
    opened: list[httpx2.AsyncClient] = []

    async def make(tier: Tier = Tier.MAX, *, token: str = TOKEN, knows_me: bool = False) -> Kit:
        user_id = await signed_in_fresh(api, identity, token)
        await subscribe(user_id, tier)
        created = await api.post(
            "/v1/kit/keys", json={"name": "Tests", "knows_me": knows_me}, headers=bearer(token)
        )
        assert created.status_code == 201, created.text
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=api_app), base_url="http://kit", timeout=60
        )
        opened.append(http)
        return Kit(
            app=api_app,
            user_id=user_id,
            key_id=uuid.UUID(created.json()["id"]),
            secret=created.json()["secret"],
            model=model,
            http=http,
            bucket=bucket,
            worker=worker,
        )

    yield make
    for client in opened:
        await client.aclose()


@pytest.fixture
async def kit(kit_for: Callable[..., Awaitable[Kit]]) -> Kit:
    return await kit_for()


PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)


async def add_paper(kit: Kit) -> uuid.UUID:
    """One licensed paper with a DOI that research can find."""
    async with kit.runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
            source_name="doi:10.1000/cells",
        )
        await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=41,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return document.id
