"""The Eulen Kit's own surface (§16.7): `/kit/v1`, spoken to with a key.

Two protocols, one Eulen. A program written for either points its client here, sends one of
Eulen's experiences as the `model`, and gets what the app gives. This module is what both have in
common around an answer: read the request, run it (`runners`), and send the answer whole or as it
comes, in the words of the protocol it was asked in (`chat_completions`, `responses`, `messages`).

**An answer fails with a status as long as it can.** Nothing of a stream is sent until its first
event is known, so a refusal that comes from the work itself still reaches the caller as an HTTP
error its client understands. After that a failure is an event of the stream.

**A caller who leaves stops their answer**, streamed or not, unless they may come back to it
(`runners._left`). Their leaving is watched for from the moment the request has been read.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any, Final, Literal, NoReturn

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from eulen.accounts import errors
from eulen.accounts.dependencies import runtime_of
from eulen.accounts.kit_keys import KitPrincipalDep
from eulen.accounts.models import Language
from eulen.chat.runtime import runtime_of as chat_runtime_of
from eulen.chat.streaming import SSE_HEADERS, EventStreamResponse
from eulen.kit import (
    asks,
    catalogue,
    chat_completions,
    counting,
    files,
    messages,
    requests,
    responses,
    runners,
    sse,
)
from eulen.kit.asks import Ask
from eulen.kit.envelopes import INTERNAL, Protocol, RefusedError, fault, protocol_of
from eulen.kit.events import Answer, Event, Failed, Quiet
from eulen.kit.models import Experience, KitRequest, KitRequestStatus
from eulen.kit.responses import Status
from eulen.observability.correlation import current_correlation_id
from eulen.services import skills as skill_library

logger = logging.getLogger(__name__)

MAX_IDEMPOTENCY_KEY: Final = 255

_LEFT: Final = 499
"""The status logged for a caller who was gone before there was an answer. Nobody receives it."""


async def _offered(request: Request) -> None:
    """`404` where this deployment does not serve the Kit, before a key is even looked at."""
    if not runtime_of(request).settings.kit_enabled:
        raise errors.not_found()


router = APIRouter(prefix="/kit/v1", tags=["kit"], dependencies=[Depends(_offered)])

IdempotencyKey = Annotated[str | None, Header(max_length=MAX_IDEMPOTENCY_KEY)]
"""A resend under the same key is given the first request's answer, and is not charged again."""


# ------------------------------------------------------------------------- answering ---


async def _read(request: Request, reader: Callable[[dict[str, Any]], Ask]) -> Ask:
    """What was asked. Read beside everything else this process is doing: a request may hold
    millions of characters, or files as base64."""
    raw = await request.body()
    try:
        return await asyncio.to_thread(lambda: reader(asks.parsed(raw)))
    except RecursionError:
        raise RefusedError("The request body is nested too deeply to be read.") from None


async def _begun(
    request: Request, kit: KitPrincipalDep, ask: Ask, idempotency_key: str | None
) -> runners.Work:
    return await _attended(
        request, runners.begin(request, kit, ask, idempotency_key=idempotency_key)
    )


@router.post("/chat/completions", summary="Ask Eulen (Chat Completions)")
async def chat_completion(
    request: Request, kit: KitPrincipalDep, idempotency_key: IdempotencyKey = None
) -> Any:
    ask = await _read(request, chat_completions.read)
    work = await _begun(request, kit, ask, idempotency_key)
    if not ask.stream:
        answer = await _whole(request, work)
        return JSONResponse(
            chat_completions.whole(
                f"chatcmpl-{work.row.id.hex}",
                _created(work.row),
                ask.experience.value,
                answer,
                work.meter.usage,
            )
        )
    return await _streamed(
        request,
        work,
        lambda events: chat_completions.stream(
            events,
            identifier=f"chatcmpl-{work.row.id.hex}",
            created=_created(work.row),
            model=ask.experience.value,
            meter=work.meter,
            include_usage=ask.usage_in_stream,
            reference=current_correlation_id(),
        ),
    )


@router.post("/messages", summary="Ask Eulen (Messages)")
async def message(
    request: Request, kit: KitPrincipalDep, idempotency_key: IdempotencyKey = None
) -> Any:
    ask = await _read(request, messages.read)
    asks.require_followable(ask, remedy="Send `stream: true`.")
    work = await _begun(request, kit, ask, idempotency_key)
    documents = messages.documents_of(ask.all_files)
    if not ask.stream:
        answer = await _whole(request, work)
        return JSONResponse(
            messages.whole(
                f"msg_{work.row.id.hex}",
                ask.experience.value,
                answer,
                work.meter.usage,
                show_thought=ask.show_thought,
                documents=documents,
            )
        )
    return await _streamed(
        request,
        work,
        lambda events: messages.stream(
            events,
            identifier=f"msg_{work.row.id.hex}",
            model=ask.experience.value,
            meter=work.meter,
            show_thought=ask.show_thought,
            documents=documents,
            reference=current_correlation_id(),
        ),
    )


@router.post("/messages/count_tokens", summary="Count what a request would send")
async def count_tokens(request: Request, kit: KitPrincipalDep) -> dict[str, int]:
    """The text of the request, which is what `usage` counts as input. A file is not in it."""
    ask = await _read(request, messages.read)
    return {"input_tokens": await asyncio.to_thread(counting.sent, ask.sent)}


@router.post("/responses", summary="Ask Eulen (Responses)")
async def response(
    request: Request, kit: KitPrincipalDep, idempotency_key: IdempotencyKey = None
) -> Any:
    ask = await _read(request, responses.read)
    work = await _begun(request, kit, ask, idempotency_key)
    if ask.stream:
        return await _streamed(
            request,
            work,
            lambda events: responses.stream(
                events, _header(work.row, ask), meter=work.meter, clock=_now
            ),
        )
    if ask.background:
        await work.close()
        header = _header(work.row, ask)
        if not work.replayed:
            return JSONResponse(responses.response(header, Status.QUEUED))
        return JSONResponse(await _as_it_stands(request, work.row, header))
    answer = await _whole(request, work)
    return JSONResponse(responses.whole(_header(work.row, ask), answer, work.meter.usage, _now()))


@router.get("/responses/{response_id}", summary="Read a response")
async def read_response(
    request: Request, kit: KitPrincipalDep, response_id: str, stream: bool = False
) -> Any:
    """Where a response stands, and its answer once it has one. What a request sent besides its
    messages (instructions, metadata) is not kept, so it is not repeated here."""
    if stream:
        asks.unsupported(
            "stream", "A response is read whole. Ask again without `stream` until it has ended."
        )
    row = await _row(request, kit, response_id)
    return JSONResponse(await _as_it_stands(request, row, _header(row, None)))


@router.delete(
    "/responses/{response_id}", summary="Not offered: deleting a response", response_model=None
)
async def delete_response(kit: KitPrincipalDep, response_id: str) -> NoReturn:
    """Always refused: an answer is kept with its key owner's account."""
    raise RefusedError(
        "A response cannot be deleted with a key. It is kept with the key owner's account, and "
        "deleted with it.",
        param="response_id",
        code="not_offered",
    )


@router.get(
    "/responses/{response_id}/input_items",
    summary="Not offered: what a response was sent",
    response_model=None,
)
async def read_input_items(kit: KitPrincipalDep, response_id: str) -> NoReturn:
    """Always refused: `GET /kit/v1/responses/{response_id}` reads the answer."""
    raise RefusedError(
        "What a response was sent cannot be read back. Keep it on your side. "
        "`GET /kit/v1/responses/{id}` reads the answer.",
        param="response_id",
        code="not_offered",
    )


@router.post("/responses/{response_id}/cancel", summary="Stop a response")
async def cancel_response(request: Request, kit: KitPrincipalDep, response_id: str) -> Any:
    """A response that has already ended is returned as it ended."""
    row = await _row(request, kit, response_id)
    if row.status == KitRequestStatus.RUNNING:
        await runners.cancel(request, kit, row)
        row = await _row(request, kit, response_id)
    found = await _as_it_stands(request, row, _header(row, None))
    if row.status == KitRequestStatus.RUNNING:
        # Its worker has been told, and closes the work at the next step it takes.
        found["status"] = Status.CANCELLED.value
    return JSONResponse(found)


async def _row(request: Request, kit: KitPrincipalDep, response_id: str) -> KitRequest:
    identifier = responses.read_id(response_id, "response_id")
    async with chat_runtime_of(request).database.session() as session:
        try:
            row = await requests.read(session, identifier, key=kit.key)
        except errors.ApiError:
            raise RefusedError(
                "There is no response with this id for this key.",
                param="response_id",
                code=errors.ErrorCode.NOT_FOUND.value,
                status_code=404,
            ) from None
        session.expunge(row)
    return row


async def _as_it_stands(
    request: Request, row: KitRequest, header: responses.Header
) -> dict[str, Any]:
    if row.status == KitRequestStatus.RUNNING:
        return responses.response(header, Status.IN_PROGRESS)
    answer = await runners.read(request, row)
    meter = runners.meter_of(row)
    for passage in answer.passages:
        meter.take(passage)
    completed = int(row.finished_at.timestamp()) if row.finished_at is not None else _now()
    return responses.whole(header, answer, meter.usage, completed)


def _header(row: KitRequest, ask: Ask | None) -> responses.Header:
    bounded = ask is not None and ask.experience is Experience.EULEN and not ask.background
    return responses.Header(
        id=row.id,
        created=_created(row),
        model=row.experience,
        background=row.background,
        previous=row.previous_request_id,
        instructions=ask.instructions if ask is not None else None,
        metadata=ask.metadata if ask is not None else None,
        effort=ask.effort if ask is not None else None,
        limit=ask.limit if ask is not None and bounded else None,
    )


def _created(row: KitRequest) -> int:
    return int(row.created_at.timestamp())


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------- sending ---


async def _whole(request: Request, work: runners.Work) -> Answer:
    """The whole answer, or its failure as an HTTP error. A caller who leaves stops it."""
    answer = Answer()

    async def gathered() -> None:
        async for event in work.each():
            answer.take(event)

    try:
        await _attended(request, gathered())
    finally:
        await _let_go(work)
    if answer.fault is not None:
        raise RefusedError.of(answer.fault)
    return answer


async def _streamed(
    request: Request,
    work: runners.Work,
    written: Callable[[AsyncIterator[Event]], AsyncIterator[str]],
) -> EventStreamResponse:
    try:
        first = await _attended(request, work.begun())
    except BaseException:
        await _let_go(work)
        raise
    if isinstance(first, Failed):
        await _let_go(work)
        raise RefusedError.of(first.fault)
    return _Stream(_settled(work, written), work)


async def _settled(
    work: runners.Work, written: Callable[[AsyncIterator[Event]], AsyncIterator[str]]
) -> AsyncIterator[str]:
    """The stream, opened in its protocol once it is known which request's answer it is: it names
    that request first of all. Until then it only says that the connection is alive."""
    events = _told(work)
    async for first in events:
        if work.waiting and isinstance(first, Quiet):
            yield sse.KEEP_ALIVE
            continue

        async def rest(first: Event = first) -> AsyncIterator[Event]:
            yield first
            async for event in events:
                yield event

        async for piece in written(rest()):
            yield piece


async def _told(work: runners.Work) -> AsyncIterator[Event]:
    """The work's events, to an end whatever happens: a stream that only stops would leave its
    reader waiting for the rest of an answer."""
    try:
        async for event in work.each():
            yield event
    except Exception:
        logger.exception("A Kit answer failed in mid-stream")
        yield Failed(fault(INTERNAL, status_code=500))


class _Stream(EventStreamResponse):
    """A stream that lets go of its work however it ends, the caller's leaving included."""

    def __init__(self, content: AsyncIterator[str], work: runners.Work) -> None:
        super().__init__(content, headers=SSE_HEADERS)
        self._work = work

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _let_go(self._work)


_closing: set[asyncio.Task[None]] = set()


async def _let_go(work: runners.Work) -> None:
    """Close the work to its end, though the request that asked for it is being cancelled."""
    closing = asyncio.create_task(work.close())
    _closing.add(closing)
    closing.add_done_callback(_closing.discard)
    await asyncio.shield(closing)


async def _attended[T](request: Request, waited: Coroutine[Any, Any, T]) -> T:
    """`waited`, for as long as the caller is there. Once they are gone it is cancelled, and given
    the time it takes to put things in order; what it finished all the same is still returned."""

    async def gone() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    work, leaving = asyncio.create_task(waited), asyncio.create_task(gone())
    try:
        await asyncio.wait({work, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            work.cancel()
            await asyncio.wait({work})
            if work.cancelled():
                raise HTTPException(status_code=_LEFT)
        return work.result()
    finally:
        work.cancel()
        leaving.cancel()
        await asyncio.wait({work, leaving})


# ------------------------------------------------------------ models, skills and files ---


@router.get("/models", summary="The experiences a key may use")
async def list_models(request: Request, kit: KitPrincipalDep) -> dict[str, Any]:
    """What the key owner's plan includes now."""
    offered = catalogue.included(kit.principal.entitlements.capabilities)
    if _protocol(request) is Protocol.ANTHROPIC:
        return {
            "data": [catalogue.anthropic_model(experience) for experience in offered],
            "has_more": False,
            "first_id": offered[0].value,
            "last_id": offered[-1].value,
        }
    return {
        "object": "list",
        "data": [catalogue.openai_model(experience) for experience in offered],
    }


@router.get("/models/{model}", summary="One experience")
async def read_model(request: Request, kit: KitPrincipalDep, model: str) -> dict[str, Any]:
    experience = catalogue.named(model)
    catalogue.require(experience, kit.principal.entitlements.capabilities)
    if _protocol(request) is Protocol.ANTHROPIC:
        return catalogue.anthropic_model(experience)
    return catalogue.openai_model(experience)


@router.get("/skills", summary="Eulen's skills")
async def list_skills(
    kit: KitPrincipalDep, accept_language: Annotated[str | None, Header()] = None
) -> dict[str, Any]:
    """Every skill a request can name in `eulen.skills`, in English, or in Arabic where
    `Accept-Language` asks for it first. At most one of a category goes with one request."""
    arabic = (accept_language or "").strip().lower().startswith(Language.AR.value)
    language = Language.AR if arabic else Language.EN
    return {
        "object": "list",
        "data": [
            {
                "id": skill.id,
                "object": "skill",
                "name": skill.name.resolve(language),
                "description": skill.description.resolve(language),
                "category": category.id.value,
                "models": [
                    experience.value
                    for experience in Experience
                    if experience is Experience.EULEN or not category.chat_only
                ],
            }
            for category in skill_library.CATEGORIES
            for skill in skill_library.members(category.id)
        ],
    }


@router.post("/files", summary="Upload a file")
async def upload_file(request: Request, kit: KitPrincipalDep) -> dict[str, Any]:
    """The same bytes are one file with one id, however often a key sends them. Uploaded again
    under another name, that file takes the new name, and deleting it deletes it for every use."""
    form = await files.read_form(request, kit)
    opened = await files.store(
        request,
        kit,
        filename=form.filename,
        mime=form.mime,
        content=form.content,
        param="file",
        renames=True,
    )
    return await _file(request, kit, opened.id, purpose=form.purpose)


@router.get("/files", summary="The files a key has sent")
async def list_files(
    request: Request,
    kit: KitPrincipalDep,
    limit: int | None = None,
    after: str | None = None,
    order: Literal["asc", "desc"] = "desc",
    purpose: str | None = None,
    page: str | None = None,
    after_id: str | None = None,
    before_id: str | None = None,
    ids: Annotated[list[str] | None, Query(alias="ids[]")] = None,
) -> dict[str, Any]:
    """The key's own files, newest first, those sent inside a request among them. In the Chat
    Completions and Responses style: `after`, `limit` (10,000 at most), `order`, and `purpose`,
    which can only be `user_data`. In the Messages style: `page`, `limit` (1,000 at most, 20 unless
    given), `ids`, and the older `after_id` and `before_id`."""
    if _protocol(request) is Protocol.ANTHROPIC:
        return await _messages_files(request, kit, limit, page, after_id, before_id, ids)
    if purpose not in (None, files.PURPOSE):
        asks.unsupported("purpose", f"Every file is listed as `{files.PURPOSE}`. Leave this out.")
    found, more = await files.listed(
        request,
        kit,
        limit=_limited(limit, most=10_000, usual=10_000),
        after=asks.upload(after, "after").id if after else None,
        oldest_first=order == "asc",
    )
    return {"object": "list", "data": [file.openai() for file in found], **_ends(found, more)}


async def _messages_files(
    request: Request,
    kit: KitPrincipalDep,
    limit: int | None,
    page: str | None,
    after_id: str | None,
    before_id: str | None,
    ids: list[str] | None,
) -> dict[str, Any]:
    places = {"page": page, "after_id": after_id, "before_id": before_id, "ids": ids}
    given = [name for name, value in places.items() if value]
    if len(given) > 1:
        raise RefusedError(f"Send `{given[0]}` or `{given[1]}`, not both.", param=given[1])
    if ids is not None and len(ids) > _MOST_NAMED:
        raise RefusedError(f"At most {_MOST_NAMED} ids at once.", param="ids")
    place = (
        files.Place.read(page, "page")
        if page
        else asks.upload(after_id or before_id, given[0]).id
        if after_id or before_id
        else None
    )
    found, more = await files.listed(
        request,
        kit,
        limit=_limited(limit, most=1_000, usual=_MOST_NAMED if ids else 20),
        after=place,
        param=given[0] if given else "page",
        # The page before a file is the nearest ones newer than it, and is read from there.
        oldest_first=bool(before_id),
        only=[asks.upload(named, "ids").id for named in ids] if ids else None,
    )
    if before_id:
        found.reverse()
    return {
        "data": [file.anthropic() for file in found],
        "next_page": str(files.Place(found[-1].created, found[-1].id))
        if more and not before_id
        else None,
        **_ends(found, more),
    }


_MOST_NAMED: Final = 100


def _limited(limit: int | None, *, most: int, usual: int) -> int:
    if limit is not None and not 1 <= limit <= most:
        raise RefusedError(f"Send a number from 1 to {most}.", param="limit")
    return limit or usual


def _ends(found: list[files.Stored], more: bool) -> dict[str, Any]:
    return {
        "has_more": more,
        "first_id": asks.file_id(found[0].id) if found else None,
        "last_id": asks.file_id(found[-1].id) if found else None,
    }


@router.get("/files/{identifier}", summary="One uploaded file")
async def read_file(request: Request, kit: KitPrincipalDep, identifier: str) -> dict[str, Any]:
    return await _file(request, kit, asks.upload(identifier, "file_id").id)


@router.delete("/files/{identifier}", summary="Delete an uploaded file")
async def delete_file(request: Request, kit: KitPrincipalDep, identifier: str) -> dict[str, Any]:
    """For good, and for every use of the same bytes. What it was sent with keeps its words, and
    can no longer be continued with it."""
    found = asks.upload(identifier, "file_id").id
    if not await files.remove(request, kit, found):
        _no_file()
    if _protocol(request) is Protocol.ANTHROPIC:
        return {"id": asks.file_id(found), "type": "file_deleted"}
    return {"id": asks.file_id(found), "object": "file", "deleted": True}


def _no_file() -> NoReturn:
    raise RefusedError(
        files.NO_FILE,
        param="file_id",
        code=errors.ErrorCode.NOT_FOUND.value,
        status_code=404,
    )


async def _file(
    request: Request, kit: KitPrincipalDep, identifier: uuid.UUID, *, purpose: str | None = None
) -> dict[str, Any]:
    found = await files.read(request, kit, identifier)
    if found is None:
        _no_file()
    if _protocol(request) is Protocol.ANTHROPIC:
        return found.anthropic()
    return found.openai() | ({"purpose": purpose} if purpose is not None else {})


def _protocol(request: Request) -> Protocol:
    return protocol_of(request.url.path, request.headers)


__all__ = ["router"]
