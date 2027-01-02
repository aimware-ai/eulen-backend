"""Responses: reading a request, and writing an answer whole, as it happens, or read back later.

An answer is one `reasoning` item, where there was any, then one `message` item with one
`output_text` part. The stream opens with `response.created` and `response.in_progress`, opens and
closes each item and part around its deltas, and ends with exactly one of `response.completed`,
`response.incomplete` and `response.failed`, each carrying the whole response as it then stands.
Every event is numbered.

The same response object is what `GET /responses/{id}` returns, so an answer followed live and one
fetched tomorrow read alike.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from eulen.accounts.errors import ErrorCode
from eulen.kit import asks, chat_completions, sse
from eulen.kit.asks import Ask, Role, Turn
from eulen.kit.catalogue import BACKGROUND
from eulen.kit.counting import Meter, Usage
from eulen.kit.envelopes import Fault, RefusedError
from eulen.kit.events import (
    Answer,
    Ending,
    Event,
    Failed,
    Finished,
    Passage,
    Quiet,
    Source,
    Thought,
)

PREFIX: Final = "resp_"


class Status(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELLED = "cancelled"


_ENDED: Final[Mapping[Ending, Status]] = {
    Ending.COMPLETE: Status.COMPLETED,
    Ending.CUT_SHORT: Status.INCOMPLETE,
    Ending.STOPPED: Status.CANCELLED,
}


def response_id(identifier: uuid.UUID) -> str:
    return f"{PREFIX}{identifier.hex}"


def read_id(value: str, param: str) -> uuid.UUID:
    try:
        return uuid.UUID(hex=value.removeprefix(PREFIX))
    except ValueError:
        raise RefusedError(
            "There is no response with this id for this key.",
            param=param,
            code=ErrorCode.NOT_FOUND.value,
            status_code=404,
        ) from None


# --------------------------------------------------------------------------- reading ---


def read(body: Mapping[str, Any]) -> Ask:
    experience = asks.experience_of(body)
    _refuse(body)
    turns: list[Turn] = []
    instructions = [asks.text_of(body, "instructions")]
    raw = body.get("input")
    if isinstance(raw, str):
        turns.append(Turn(Role.USER, asks.clean(raw, "input")))
    else:
        for index, item in enumerate(asks.list_of(raw, "input")):
            _item(asks.object_of(item, f"input[{index}]"), f"input[{index}]", turns, instructions)
    said = asks.conversation(turns, "input")
    reasoning = body.get("reasoning")
    effort = None
    if reasoning is not None:
        effort = asks.object_of(reasoning, "reasoning").get("effort")
    previous = asks.text_of(body, "previous_response_id")
    background = asks.flag(body, "background")
    if background and experience not in BACKGROUND:
        asks.unsupported(
            "background",
            f"`{experience}` answers while you wait and keeps nothing to come back to. Leave "
            "`background` out, and send `stream: true` to keep the connection open meanwhile.",
        )
    ask = Ask(
        experience=experience,
        question=said.question,
        history=said.history,
        files=said.files,
        instructions=asks.instructions_of(instructions, "instructions"),
        options=asks.options_of(body, experience),
        effort=asks.effort_of(effort, "reasoning.effort", experience),
        effort_param="reasoning.effort",
        limit=asks.bound(body, "max_output_tokens"),
        stream=asks.flag(body, "stream"),
        background=background,
        previous=read_id(previous, "previous_response_id") if previous else None,
        metadata=_metadata(body.get("metadata")),
    )
    asks.require_followable(
        ask, remedy="Send `stream: true`, or `background: true` and read the response by its id."
    )
    return ask


def _metadata(raw: object) -> dict[str, str] | None:
    if raw is None:
        return None
    found = asks.object_of(raw, "metadata")
    if not all(isinstance(value, str) for value in found.values()):
        asks.wrong("metadata", "an object whose values are strings")
    for name, value in found.items():
        asks.clean(name, "metadata")
        asks.clean(value, "metadata")
    return found


def _refuse(body: Mapping[str, Any]) -> None:
    asks.no_tools(body, search="web_search")
    asks.refuse_if_set(body, "top_logprobs", "Token probabilities are not available.")
    asks.refuse_if_set(
        body,
        "conversation",
        "Continue an answer with `previous_response_id`, or send the earlier messages in `input`.",
    )
    asks.refuse_if_set(body, "prompt", "Saved prompts are not available. Send `instructions`.")
    text = body.get("text")
    if text is not None:
        wanted = asks.object_of(text, "text").get("format")
        if wanted is not None and asks.object_of(wanted, "text.format").get("type") != "text":
            chat_completions.no_schema("text.format")


_PASSED_OVER: Final = frozenset({"reasoning", "web_search_call", "file_search_call"})
"""Items of an earlier answer that are about how it was made. A client that sends a whole answer
back includes them, and the next answer does not need them."""


def _item(
    item: Mapping[str, Any], place: str, turns: list[Turn], instructions: list[str | None]
) -> None:
    kind = item.get("type", "message")
    if kind in _PASSED_OVER:
        return
    if kind == "item_reference":
        asks.unsupported(
            place, "Send the earlier message itself, or continue with `previous_response_id`."
        )
    if kind != "message":
        asks.unsupported(
            place,
            "Only messages are read. Eulen brings its own tools, so leave tool calls and their "
            "results out, or say what a tool found in a user message.",
        )
    role = item.get("role")
    text, files = _content(item.get("content"), f"{place}.content")
    if role in ("system", "developer"):
        if files:
            asks.unsupported(f"{place}.content", "Send files in a user message.")
        instructions.append(text)
    elif role == "user":
        turns.append(Turn(Role.USER, text, files))
    elif role == "assistant":
        turns.append(Turn(Role.ASSISTANT, text))
    else:
        asks.wrong(f"{place}.role", "`system`, `developer`, `user` or `assistant`")


def _content(raw: object, place: str) -> tuple[str, tuple[asks.File, ...]]:
    if isinstance(raw, str):
        return asks.clean(raw, place), ()
    texts: list[str] = []
    files: list[asks.File] = []
    for index, item in enumerate(asks.list_of(raw, place)):
        at = f"{place}[{index}]"
        part = asks.object_of(item, at)
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text"):
            texts.append(asks.text_of(part, "text", f"{at}.text") or "")
        elif kind == "refusal":
            texts.append(asks.text_of(part, "refusal", f"{at}.refusal") or "")
        elif kind in ("input_image", "input_file"):
            files.append(_file(part, at, image=kind == "input_image"))
        elif kind == "input_audio":
            asks.unsupported(
                at, "Audio inside a message is not read. Upload it with `POST /kit/v1/files`."
            )
        else:
            asks.wrong(f"{at}.type", "`input_text`, `input_image` or `input_file`")
    return "\n".join(texts), tuple(files)


def _file(part: Mapping[str, Any], at: str, *, image: bool) -> asks.File:
    if part.get("file_id") is not None:
        return asks.upload(part["file_id"], f"{at}.file_id")
    if part.get("file_url") is not None:
        asks.remote(f"{at}.file_url")
    name = "image_url" if image else "file_data"
    data = asks.text_of(part, name, f"{at}.{name}")
    if not data:
        asks.wrong(at, f"an object with `file_id` or `{name}`")
    filename = asks.text_of(part, "filename", f"{at}.filename")
    return asks.inline(data, f"{at}.{name}", filename=filename)


# --------------------------------------------------------------------------- writing ---


@dataclass(frozen=True, slots=True)
class Header:
    """What of a response is known before its answer, and repeated in every copy of it."""

    id: uuid.UUID
    created: int
    model: str
    background: bool = False
    previous: uuid.UUID | None = None
    instructions: str | None = None
    metadata: Mapping[str, str] | None = None
    effort: str | None = None
    limit: int | None = None


def usage(counted: Usage) -> dict[str, Any]:
    return {
        "input_tokens": counted.sent,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": counted.received,
        "output_tokens_details": {"reasoning_tokens": counted.thought},
        "total_tokens": counted.total,
    }


_ERROR_CODES: Final[Mapping[int, str]] = {
    400: "invalid_prompt",
    413: "invalid_prompt",
    429: "rate_limit_exceeded",
}
"""This protocol's failed response names its error from a closed list, so Eulen's own code goes in
the sentence's place only where the list has nothing closer than `server_error`."""


def error(fault: Fault) -> dict[str, Any]:
    return {"code": _ERROR_CODES.get(fault.status, "server_error"), "message": fault.message}


def response(
    header: Header,
    status: Status,
    *,
    output: list[dict[str, Any]] | None = None,
    counted: Usage | None = None,
    fault: Fault | None = None,
    completed: int | None = None,
) -> dict[str, Any]:
    return {
        "id": response_id(header.id),
        "object": "response",
        "created_at": header.created,
        "completed_at": completed,
        "status": status.value,
        "background": header.background,
        "error": error(fault) if fault is not None else None,
        "incomplete_details": {"reason": "max_output_tokens"}
        if status is Status.INCOMPLETE
        else None,
        "instructions": header.instructions,
        "max_output_tokens": header.limit,
        "metadata": dict(header.metadata or {}),
        "model": header.model,
        "output": output or [],
        "parallel_tool_calls": False,
        "previous_response_id": response_id(header.previous) if header.previous else None,
        "reasoning": {"effort": header.effort, "summary": None},
        "store": True,
        "temperature": None,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": usage(counted) if counted is not None else None,
        "user": None,
    }


def annotation(source: Source, start: int, end: int) -> dict[str, Any] | None:
    if source.file_id is not None:
        return {
            "type": "file_citation",
            "file_id": source.file_id,
            "filename": source.title,
            "index": start,
        }
    if source.url is not None:
        return {
            "type": "url_citation",
            "url": source.url,
            "title": source.title,
            "start_index": start,
            "end_index": end,
        }
    return None


def _thought_item(header: Header, text: str | None, status: str) -> dict[str, Any]:
    return {
        "id": f"rs_{header.id.hex}",
        "type": "reasoning",
        "summary": [] if text is None else [{"type": "summary_text", "text": text}],
        "status": status,
    }


def _message_item(
    header: Header, text: str | None, noted: list[dict[str, Any]], status: str
) -> dict[str, Any]:
    return {
        "id": f"msg_{header.id.hex}",
        "type": "message",
        "role": "assistant",
        "status": status,
        "content": [] if text is None else [_part(text, noted)],
    }


def _part(text: str, noted: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "output_text", "text": text, "annotations": noted, "logprobs": []}


@dataclass(slots=True)
class _Written:
    """What of an answer has been written so far."""

    thought: list[str] = field(default_factory=list)
    text: list[str] = field(default_factory=list)
    noted: list[dict[str, Any]] = field(default_factory=list)
    position: int = 0

    def add(self, passage: Passage) -> list[dict[str, Any]]:
        end = self.position + len(passage.text)
        found = [
            item
            for source in passage.sources
            if (item := annotation(source, end - passage.marker, end)) is not None
        ]
        self.text.append(passage.text)
        self.noted += found
        self.position = end
        return found

    def output(self, header: Header, status: str) -> list[dict[str, Any]]:
        items = []
        if self.thought:
            items.append(_thought_item(header, "".join(self.thought), "completed"))
        if self.text:
            items.append(_message_item(header, "".join(self.text), self.noted, status))
        return items


def whole(header: Header, answer: Answer, counted: Usage, completed: int) -> dict[str, Any]:
    """A response whose answer has ended, however it ended."""
    written = _Written(thought=[answer.thought] if answer.thought else [])
    for passage in answer.passages:
        written.add(passage)
    failed = answer.fault is not None
    status = Status.FAILED if failed else _ENDED[answer.ending or Ending.COMPLETE]
    return response(
        header,
        status,
        output=written.output(header, "completed" if status is Status.COMPLETED else "incomplete"),
        counted=counted,
        fault=answer.fault,
        completed=completed if status is Status.COMPLETED else None,
    )


async def stream(
    events: AsyncIterator[Event], header: Header, *, meter: Meter, clock: Any
) -> AsyncIterator[str]:
    number = -1

    def event(kind: str, **fields: Any) -> str:
        nonlocal number
        number += 1
        return sse.data({"type": kind, "sequence_number": number, **fields}, event=kind)

    written = _Written()
    thought_id, message_id = f"rs_{header.id.hex}", f"msg_{header.id.hex}"
    thinking = writing = False

    def close_thought() -> list[str]:
        text = "".join(written.thought)
        at = {"item_id": thought_id, "output_index": 0, "summary_index": 0}
        return [
            event("response.reasoning_summary_text.done", **at, text=text),
            event(
                "response.reasoning_summary_part.done",
                **at,
                part={"type": "summary_text", "text": text},
            ),
            event(
                "response.output_item.done",
                output_index=0,
                item=_thought_item(header, text, "completed"),
            ),
        ]

    opened = response(header, Status.IN_PROGRESS)
    yield event("response.created", response=opened)
    yield event("response.in_progress", response=opened)
    async for found in events:
        index = 1 if written.thought else 0
        match found:
            case Quiet():
                yield sse.KEEP_ALIVE
            case Thought(text) if not written.text:
                at = {"item_id": thought_id, "output_index": 0, "summary_index": 0}
                if not thinking:
                    thinking = True
                    yield event(
                        "response.output_item.added",
                        output_index=0,
                        item=_thought_item(header, None, "in_progress"),
                    )
                    yield event(
                        "response.reasoning_summary_part.added",
                        **at,
                        part={"type": "summary_text", "text": ""},
                    )
                written.thought.append(text)
                yield event("response.reasoning_summary_text.delta", **at, delta=text)
            case Passage(text):
                if thinking:
                    thinking = False
                    for closing in close_thought():
                        yield closing
                place = {"item_id": message_id, "output_index": index, "content_index": 0}
                if not writing:
                    writing = True
                    yield event(
                        "response.output_item.added",
                        output_index=index,
                        item=_message_item(header, None, [], "in_progress"),
                    )
                    yield event("response.content_part.added", **place, part=_part("", []))
                yield event("response.output_text.delta", **place, delta=text, logprobs=[])
                already = len(written.noted)
                for offset, noted in enumerate(written.add(found)):
                    yield event(
                        "response.output_text.annotation.added",
                        **place,
                        annotation=noted,
                        annotation_index=already + offset,
                    )
            case Finished(ending):
                status = _ENDED[ending]
                if thinking:
                    thinking = False
                    for closing in close_thought():
                        yield closing
                state = "completed" if status is Status.COMPLETED else "incomplete"
                if writing:
                    place = {"item_id": message_id, "output_index": index, "content_index": 0}
                    text = "".join(written.text)
                    yield event("response.output_text.done", **place, text=text, logprobs=[])
                    yield event(
                        "response.content_part.done", **place, part=_part(text, written.noted)
                    )
                    yield event(
                        "response.output_item.done",
                        output_index=index,
                        item=_message_item(header, text, written.noted, state),
                    )
                yield event(
                    "response.completed" if status is Status.COMPLETED else "response.incomplete",
                    response=response(
                        header,
                        status,
                        output=written.output(header, state),
                        counted=meter.usage,
                        completed=clock() if status is Status.COMPLETED else None,
                    ),
                )
            case Failed(fault):
                yield event(
                    "response.failed",
                    response=response(
                        header,
                        Status.FAILED,
                        output=written.output(header, "incomplete"),
                        counted=meter.usage,
                        fault=fault,
                    ),
                )


__all__ = [
    "Header",
    "Status",
    "annotation",
    "read",
    "read_id",
    "response",
    "response_id",
    "stream",
    "usage",
    "whole",
]
