"""Messages: reading a request, and writing an answer whole or as it happens.

An answer is a `thinking` block, where the caller asked to see thinking and there was any, then
`text` blocks. The stream opens with `message_start`, opens and closes each block around its deltas,
says how the answer ended and what it used in `message_delta`, and closes with `message_stop`.
`ping` keeps a quiet connection open. A failure after the stream began is an `error` event, and
nothing follows it.

**A cited passage is a block of its own**, because this protocol ties a citation to the block that
carries it. A file the caller sent, cited at a page, is a `page_location`; a source with a public
address is a `web_search_result_location`. Anything else has no honest shape here, and is in the
answer's own list of sources (`sources.py`).

**Thinking is shown where it was asked for** (`thinking`). A client that did not ask may well read
`content[0].text`, and a block it did not expect would break it.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final

from eulen.kit import asks, chat_completions, sse
from eulen.kit.asks import Ask, Role, Turn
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

_STOP: Final[Mapping[Ending, str]] = {
    Ending.COMPLETE: "end_turn",
    Ending.CUT_SHORT: "max_tokens",
    Ending.STOPPED: "max_tokens",
}


# --------------------------------------------------------------------------- reading ---


def read(body: Mapping[str, Any]) -> Ask:
    experience = asks.experience_of(body)
    asks.no_tools(body, search="web_search_")
    asks.refuse_if_set(
        body, "stop_sequences", "Eulen ends its own answers. Leave `stop_sequences` out."
    )
    output = body.get("output_config")
    effort = None
    if output is not None:
        effort = asks.object_of(output, "output_config").get("effort")
        if output.get("format") is not None:
            chat_completions.no_schema("output_config.format")
    asks.refuse_if_set(body, "output_format", "Answers cannot be held to a JSON format.")
    instructions = [_system(body.get("system"))]
    turns: list[Turn] = []
    documents = itertools.count()
    for index, raw in enumerate(asks.list_of(body.get("messages"), "messages")):
        place = f"messages.{index}"
        message = asks.object_of(raw, place)
        role = message.get("role")
        text, files = _content(message.get("content"), f"{place}.content", documents)
        if role == "user":
            turns.append(Turn(Role.USER, text, files))
        elif role == "assistant":
            turns.append(Turn(Role.ASSISTANT, text))
        elif role == "system":
            instructions.append(text)
        else:
            asks.wrong(f"{place}.role", "`user` or `assistant`")
    said = asks.conversation(turns, "messages")
    ask = Ask(
        experience=experience,
        question=said.question,
        history=said.history,
        files=said.files,
        instructions=asks.instructions_of(instructions, "system"),
        options=asks.options_of(body, experience),
        effort=asks.effort_of(effort, "output_config.effort", experience),
        effort_param="output_config.effort",
        limit=asks.bound(body, "max_tokens"),
        stream=asks.flag(body, "stream"),
        show_thought=_shows(body.get("thinking")),
    )
    return ask


def _shows(raw: object) -> bool:
    if raw is None:
        return False
    thinking = asks.object_of(raw, "thinking")
    if thinking.get("type") not in ("enabled", "adaptive", "disabled"):
        asks.wrong("thinking.type", "`enabled`, `adaptive` or `disabled`")
    return thinking["type"] != "disabled" and thinking.get("display") != "omitted"


def _system(raw: object) -> str | None:
    if raw is None or isinstance(raw, str):
        return None if raw is None else asks.clean(raw, "system")
    return asks.joined(
        asks.text_of(asks.object_of(block, f"system.{index}"), "text", f"system.{index}.text")
        for index, block in enumerate(asks.list_of(raw, "system"))
    )


_PASSED_OVER: Final = frozenset(
    {"thinking", "redacted_thinking", "server_tool_use", "web_search_tool_result"}
)


def _content(
    raw: object, place: str, documents: Iterator[int]
) -> tuple[str, tuple[asks.File, ...]]:
    """A message's text and files. `documents` numbers every document of the request, in order, as
    this protocol's citations do: those sent as text in content blocks too, which are not files
    here, and never an image."""
    if isinstance(raw, str):
        return asks.clean(raw, place), ()
    texts: list[str] = []
    files: list[asks.File] = []
    for index, item in enumerate(asks.list_of(raw, place)):
        at = f"{place}.{index}"
        block = asks.object_of(item, at)
        kind = block.get("type")
        if kind in _PASSED_OVER:
            continue
        if kind == "text":
            texts.append(asks.text_of(block, "text", f"{at}.text") or "")
        elif kind in ("image", "document"):
            found = _file(block, at, documents, image=kind == "image")
            if kind == "document":
                number = next(documents)
                found = found if isinstance(found, str) else replace(found, document=number)
            if isinstance(found, str):
                texts.append(found)
            else:
                files.append(found)
        elif kind == "search_result":
            inner, _ = _content(block.get("content"), f"{at}.content", documents)
            about = (asks.text_of(block, name, f"{at}.{name}") for name in ("title", "source"))
            texts.append("\n".join(part for part in (*about, inner) if part))
        elif kind in ("tool_use", "tool_result"):
            asks.unsupported(
                at,
                "This block is part of a tool call, and Eulen does not call the caller's tools. "
                "Leave it out, or say what the tool found in a text block.",
            )
        else:
            asks.wrong(f"{at}.type", "`text`, `image` or `document`")
    return "\n".join(texts), tuple(files)


def _file(
    block: Mapping[str, Any], at: str, documents: Iterator[int], *, image: bool
) -> asks.File | str:
    """A file, or the words of a document sent as content blocks."""
    source = asks.object_of(block.get("source"), f"{at}.source")
    place = f"{at}.source"
    title = asks.text_of(block, "title", f"{at}.title")
    kind = source.get("type")
    if kind == "url":
        asks.remote(f"{place}.url")
    if kind == "file":
        return asks.upload(source.get("file_id"), f"{place}.file_id")
    if kind == "base64":
        data = asks.text_of(source, "data", f"{place}.data")
        mime = asks.text_of(source, "media_type", f"{place}.media_type")
        if not data or not mime:
            asks.wrong(place, "an object with `media_type` and `data`")
        return asks.inline(data, f"{place}.data", mime=mime, filename=title)
    if kind == "text" and not image:
        text = asks.text_of(source, "data", f"{place}.data")
        if not text:
            asks.wrong(f"{place}.data", "the document's text")
        name = title if title and title.endswith(".txt") else f"{title or 'document'}.txt"
        return asks.Inline(name, "text/plain", text.encode(), f"{place}.data")
    if kind == "content" and not image:
        inner, _ = _content(source.get("content"), f"{place}.content", documents)
        return asks.joined([title, inner]) or ""
    asks.wrong(f"{place}.type", "`base64` or `file`" if image else "`base64`, `text` or `file`")


# --------------------------------------------------------------------------- writing ---


def usage(counted: Usage) -> dict[str, Any]:
    return {
        "input_tokens": counted.sent,
        "output_tokens": counted.received,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }


def citation(source: Source, documents: Mapping[int, int]) -> dict[str, Any] | None:
    """`documents` is `documents_of` the request's files."""
    if source.file is not None and source.page is not None and source.file in documents:
        return {
            "type": "page_location",
            "cited_text": source.quote,
            "document_index": documents[source.file],
            "document_title": source.title,
            "start_page_number": source.page,
            "end_page_number": source.page + 1,
            "file_id": source.file_id,
        }
    if source.url is not None:
        return {
            "type": "web_search_result_location",
            "cited_text": source.quote,
            "url": source.url,
            "title": source.title,
            "encrypted_index": source.id,
        }
    return None


def documents_of(files: Sequence[asks.File]) -> dict[int, int]:
    """Each file's place among the request's documents, by its place among its files."""
    return {place: file.document for place, file in enumerate(files) if file.document is not None}


def _citations(passage: Passage, documents: Mapping[int, int]) -> list[dict[str, Any]]:
    found = (citation(source, documents) for source in passage.sources)
    return [item for item in found if item is not None]


def whole(
    identifier: str,
    model: str,
    answer: Answer,
    counted: Usage,
    *,
    show_thought: bool,
    documents: Mapping[int, int],
) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if show_thought and answer.thought:
        content.append({"type": "thinking", "thinking": answer.thought, "signature": identifier})
    plain: dict[str, Any] | None = None
    for passage in answer.passages:
        cited = _citations(passage, documents)
        if cited or plain is None:
            block = {"type": "text", "text": passage.text, "citations": cited or None}
            content.append(block)
            plain = None if cited else block
        else:
            plain["text"] += passage.text
    return {
        "id": identifier,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": _STOP[answer.ending or Ending.COMPLETE],
        "stop_sequence": None,
        "usage": usage(counted),
    }


async def stream(
    events: AsyncIterator[Event],
    *,
    identifier: str,
    model: str,
    meter: Meter,
    show_thought: bool,
    documents: Mapping[int, int],
    reference: str | None,
) -> AsyncIterator[str]:
    def event(kind: str, **fields: Any) -> str:
        return sse.data({"type": kind, **fields}, event=kind)

    index = -1
    open_block: str | None = None

    def start(kind: str) -> str:
        nonlocal index, open_block
        index += 1
        open_block = kind
        block = (
            {"type": "thinking", "thinking": "", "signature": ""}
            if kind == "thinking"
            else {"type": "text", "text": "", "citations": None}
        )
        return event("content_block_start", index=index, content_block=block)

    def close() -> list[str]:
        nonlocal open_block
        if open_block is None:
            return []
        said = []
        if open_block == "thinking":
            # An opaque value this protocol's clients keep with the block and send back. Nothing is
            # verified by it: thinking sent back is passed over (`_PASSED_OVER`).
            signed = {"type": "signature_delta", "signature": identifier}
            said.append(event("content_block_delta", index=index, delta=signed))
        open_block = None
        return [*said, event("content_block_stop", index=index)]

    yield event(
        "message_start",
        message={
            "id": identifier,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage(Usage(sent=meter.sent)),
        },
    )
    answered = False
    async for found in events:
        match found:
            case Quiet():
                yield event("ping")
            case Thought(text) if show_thought and not answered:
                if open_block is None:
                    yield start("thinking")
                thought = {"type": "thinking_delta", "thinking": text}
                yield event("content_block_delta", index=index, delta=thought)
            case Passage(text):
                answered = True
                cited = _citations(found, documents)
                if open_block == "thinking" or (cited and open_block is not None):
                    for closing in close():
                        yield closing
                if open_block is None:
                    yield start("text")
                said = {"type": "text_delta", "text": text}
                yield event("content_block_delta", index=index, delta=said)
                for item in cited:
                    noted = {"type": "citations_delta", "citation": item}
                    yield event("content_block_delta", index=index, delta=noted)
                if cited:
                    for closing in close():
                        yield closing
            case Finished(ending):
                for closing in close():
                    yield closing
                yield event(
                    "message_delta",
                    delta={"stop_reason": _STOP[ending], "stop_sequence": None},
                    usage=usage(meter.usage),
                )
                yield event("message_stop")
            case Failed(fault):
                yield failure(fault, reference)


def failure(fault: Fault, reference: str | None) -> str:
    return sse.data(body(Protocol.ANTHROPIC, fault, reference), event="error")


__all__ = ["citation", "documents_of", "read", "stream", "usage", "whole"]
