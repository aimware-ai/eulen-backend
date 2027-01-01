"""Chat Completions: reading a request, and writing an answer whole or as it happens.

The stream is `chat.completion.chunk` objects: one that opens the message, one per piece of
reasoning or answer, one that carries the finish reason, one with the usage where the caller asked
for it, then `[DONE]`. Its sources are `url_citation` annotations, the only kind this protocol has;
a source with no address is in the answer's own list of sources (`sources.py`) and nowhere else.

Reasoning has no field of its own here, so it travels as `reasoning_content`, the name the clients
that show reasoning already read. Nothing breaks in one that does not.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any, Final

from eulen.kit import asks, sse
from eulen.kit.asks import Ask, Role, Turn
from eulen.kit.catalogue import CARDS
from eulen.kit.counting import Meter, Usage
from eulen.kit.envelopes import Fault, Protocol, body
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
from eulen.kit.models import Experience

_FINISH: Final[Mapping[Ending, str]] = {
    Ending.COMPLETE: "stop",
    Ending.CUT_SHORT: "length",
    Ending.STOPPED: "length",
}
"""An answer someone stopped is not a complete one, and this protocol has one way to say so."""

DONE: Final = "data: [DONE]\n\n"


# --------------------------------------------------------------------------- reading ---


def read(body: Mapping[str, Any]) -> Ask:
    experience = asks.experience_of(body)
    _refuse(body, experience)
    turns: list[Turn] = []
    instructions: list[str] = []
    for index, raw in enumerate(asks.list_of(body.get("messages"), "messages")):
        place = f"messages[{index}]"
        message = asks.object_of(raw, place)
        role = message.get("role")
        text, files = _content(message.get("content"), f"{place}.content")
        if role in ("system", "developer"):
            if files:
                asks.unsupported(f"{place}.content", "Send files in a user message.")
            instructions.append(text)
        elif role == "user":
            turns.append(Turn(Role.USER, text, files))
        elif role == "assistant":
            if message.get("tool_calls") or message.get("function_call"):
                _no_calls(place)
            turns.append(Turn(Role.ASSISTANT, text))
        elif role in ("tool", "function"):
            _no_calls(place)
        else:
            asks.wrong(f"{place}.role", "`system`, `developer`, `user` or `assistant`")
    said = asks.conversation(turns, "messages")
    options = body.get("stream_options")
    stream = asks.flag(body, "stream")
    ask = Ask(
        experience=experience,
        question=said.question,
        history=said.history,
        files=said.files,
        instructions=asks.instructions_of(instructions, "messages"),
        options=asks.options_of(body, experience),
        effort=asks.effort_of(body.get("reasoning_effort"), "reasoning_effort", experience),
        limit=asks.bound(body, "max_completion_tokens", "max_tokens"),
        stream=stream,
        usage_in_stream=options is not None
        and asks.flag(asks.object_of(options, "stream_options"), "include_usage"),
    )
    asks.require_followable(
        ask,
        remedy="Send `stream: true`, or use `POST /kit/v1/responses` with `background: true`.",
    )
    return ask


def _no_calls(place: str) -> None:
    asks.unsupported(
        place,
        "This message is part of a tool call, and Eulen does not call the caller's tools. Leave "
        "it out, or say what the tool found in a user message.",
    )


def _refuse(body: Mapping[str, Any], experience: Experience) -> None:
    asks.no_tools(body.get("tools"), "tools", searches=("web_search",))
    asks.refuse_if_set(body, "functions", "Eulen brings its own tools. Leave `functions` out.")
    if body.get("n") not in (None, 1):
        asks.unsupported("n", "Eulen gives one answer to a request. Leave `n` out, or send 1.")
    asks.refuse_if_set(body, "stop", "Eulen ends its own answers. Leave `stop` out.")
    asks.refuse_if_set(body, "logprobs", "Token probabilities are not available.")
    asks.refuse_if_set(body, "top_logprobs", "Token probabilities are not available.")
    asks.refuse_if_set(body, "logit_bias", "Token weights cannot be set. Leave `logit_bias` out.")
    asks.refuse_if_set(body, "audio", "Answers are text. Leave `audio` out.")
    if (modalities := body.get("modalities")) is not None and modalities != ["text"]:
        asks.unsupported(
            "modalities", 'Answers are text. Leave `modalities` out, or send ["text"].'
        )
    if (wanted := body.get("response_format")) is not None:
        kind = asks.object_of(wanted, "response_format").get("type")
        if kind != "text" and not (kind == "json_object" and experience in CARDS):
            no_schema("response_format")


def no_schema(param: str) -> None:
    asks.unsupported(
        param,
        f"Answers cannot be held to a JSON format. Leave `{param}` out. "
        f"`{Experience.FLASHCARDS}` and `{Experience.QUIZ}` always answer in JSON.",
    )


def _content(raw: object, place: str) -> tuple[str, tuple[asks.File, ...]]:
    if raw is None:
        return "", ()
    if isinstance(raw, str):
        return asks.clean(raw, place), ()
    texts: list[str] = []
    files: list[asks.File] = []
    for index, item in enumerate(asks.list_of(raw, place)):
        at = f"{place}[{index}]"
        part = asks.object_of(item, at)
        kind = part.get("type")
        if kind in ("text", "refusal"):
            texts.append(asks.text_of(part, kind, f"{at}.{kind}") or "")
        elif kind == "image_url":
            image = asks.object_of(part.get("image_url"), f"{at}.image_url")
            url = asks.text_of(image, "url", f"{at}.image_url.url")
            if not url:
                asks.wrong(f"{at}.image_url.url", "a `data:` URL holding the image as base64")
            files.append(asks.inline(url, f"{at}.image_url.url"))
        elif kind == "file":
            file = asks.object_of(part.get("file"), f"{at}.file")
            if file.get("file_id") is not None:
                files.append(asks.upload(file["file_id"], f"{at}.file.file_id"))
            else:
                data = asks.text_of(file, "file_data", f"{at}.file.file_data")
                if not data:
                    asks.wrong(f"{at}.file", "an object with `file_id` or `file_data`")
                name = asks.text_of(file, "filename", f"{at}.file.filename")
                files.append(asks.inline(data, f"{at}.file.file_data", filename=name))
        elif kind == "input_audio":
            asks.unsupported(
                at, "Audio inside a message is not read. Upload it with `POST /kit/v1/files`."
            )
        else:
            asks.wrong(f"{at}.type", "`text`, `image_url` or `file`")
    return "\n".join(texts), tuple(files)


# --------------------------------------------------------------------------- writing ---


def usage(counted: Usage) -> dict[str, Any]:
    return {
        "prompt_tokens": counted.sent,
        "completion_tokens": counted.received,
        "total_tokens": counted.total,
        "completion_tokens_details": {"reasoning_tokens": counted.thought},
        "prompt_tokens_details": {"cached_tokens": 0},
    }


def annotation(source: Source, start: int, end: int) -> dict[str, Any] | None:
    if source.url is None:
        return None
    return {
        "type": "url_citation",
        "url_citation": {
            "url": source.url,
            "title": source.title,
            "start_index": start,
            "end_index": end,
        },
    }


def noted_in(passage: Passage, begins: int) -> list[dict[str, Any]]:
    """`passage`'s sources, placed at its citation marker in an answer it starts at `begins` of."""
    end = begins + len(passage.text)
    found = (annotation(source, end - passage.marker, end) for source in passage.sources)
    return [item for item in found if item is not None]


def whole(
    identifier: str, created: int, model: str, answer: Answer, counted: Usage
) -> dict[str, Any]:
    noted: list[dict[str, Any]] = []
    position = 0
    for passage in answer.passages:
        noted += noted_in(passage, position)
        position += len(passage.text)
    message: dict[str, Any] = {
        "role": "assistant",
        "content": answer.text,
        "refusal": None,
        "annotations": noted,
    }
    if answer.thought:
        message["reasoning_content"] = answer.thought
    return {
        "id": identifier,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "logprobs": None,
                "finish_reason": _FINISH[answer.ending or Ending.COMPLETE],
            }
        ],
        "usage": usage(counted),
    }


async def stream(
    events: AsyncIterator[Event],
    *,
    identifier: str,
    created: int,
    model: str,
    meter: Meter,
    include_usage: bool,
    reference: str | None,
) -> AsyncIterator[str]:
    def chunk(delta: dict[str, Any] | None, finish: str | None = None) -> dict[str, Any]:
        found: dict[str, Any] = {
            "id": identifier,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": []
            if delta is None
            else [{"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}],
        }
        if include_usage:
            found["usage"] = None
        return found

    yield sse.data(chunk({"role": "assistant", "content": "", "refusal": None}))
    position = 0
    async for event in events:
        meter.take(event)
        match event:
            case Quiet():
                yield sse.KEEP_ALIVE
            case Thought(text):
                yield sse.data(chunk({"reasoning_content": text}))
            case Passage(text):
                delta: dict[str, Any] = {"content": text}
                if noted := noted_in(event, position):
                    delta["annotations"] = noted
                position += len(text)
                yield sse.data(chunk(delta))
            case Finished(ending):
                yield sse.data(chunk({}, _FINISH[ending]))
                if include_usage:
                    yield sse.data(chunk(None) | {"usage": usage(meter.usage)})
            case Failed(fault):
                yield failure(fault, reference)
    yield DONE


def failure(fault: Fault, reference: str | None) -> str:
    """A failure after the stream began. This protocol has no event for one; a payload that holds
    `error` is what its clients raise from."""
    return sse.data(body(Protocol.OPENAI, fault, reference))


__all__ = ["DONE", "annotation", "no_schema", "read", "stream", "usage", "whole"]
