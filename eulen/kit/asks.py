"""What a caller asked for, once the protocol it arrived in no longer matters.

Each protocol's module reads its own request into an `Ask`; a runner reads nothing else. The
reading is by hand rather than through a schema of the whole protocol, for one reason: what makes
a refusal useful is the exact field and a sentence on what to send instead, and a union of forty
message parts tried one after another can say neither.

**Three answers to a field, and no fourth.**

- *Honoured*: it changes the answer.
- *Accepted without effect*: sampling values, `user`, `metadata`, `store`, cache hints and the
  like. Clients send these on every request, and refusing them would refuse the client. The
  documentation says they do nothing.
- *RefusedError*, with the field named: anything whose absence the caller would only discover from a
  wrong answer, such as their own tools, several choices, a stop sequence or a JSON schema.

A field this release has never heard of is in the second group: the protocols grow faster than
any list of their fields.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, NoReturn

from fastapi import Request

from eulen.accounts.errors import ErrorCode
from eulen.chat.kit_threads import MAX_HISTORY_CHARACTERS, MAX_HISTORY_MESSAGES
from eulen.chat.schemas import MAX_MESSAGE_CHARACTERS
from eulen.inference import caller
from eulen.kit.catalogue import CARDS, LONG, named
from eulen.kit.envelopes import RefusedError
from eulen.kit.models import Experience
from eulen.workspace.card_generation import MAX_CARDS

EXTENSION: Final = "eulen"
"""The one field the Kit adds to each protocol, holding Eulen's own options."""

FILE_PREFIX: Final = "file-"


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class Upload:
    """A file the caller uploaded before, by the id they were given."""

    id: uuid.UUID
    param: str
    document: int | None = None
    """Its place among the request's documents, in the protocol that counts them (`messages`)."""


@dataclass(frozen=True, slots=True)
class Inline:
    """A file sent inside the request."""

    filename: str
    mime: str
    content: bytes
    param: str
    document: int | None = None


File = Upload | Inline


@dataclass(frozen=True, slots=True)
class Turn:
    role: Role
    text: str
    files: tuple[File, ...] = ()


@dataclass(frozen=True, slots=True)
class Options:
    """`eulen` in a request."""

    skills: tuple[str, ...] = ()
    count: int | None = None


@dataclass(frozen=True, slots=True)
class Ask:
    experience: Experience
    question: str
    history: tuple[Turn, ...] = ()
    files: tuple[File, ...] = ()
    """The question's own files. An earlier message keeps its own (`Turn.files`)."""

    instructions: str | None = None
    options: Options = Options()
    effort: str | None = None
    effort_param: str = "reasoning_effort"
    limit: int | None = None
    """The most tokens of answer the caller wants, for `eulen` alone: a report, a deliberation, a
    draft and a set of cards are finished works, and half of one is not a shorter one. Nor does it
    bind an answer in the background, which nobody is there to cut."""

    stream: bool = False
    usage_in_stream: bool = False
    show_thought: bool = True
    background: bool = False
    previous: uuid.UUID | None = None
    metadata: Mapping[str, str] | None = None

    @property
    def all_files(self) -> tuple[File, ...]:
        """Every file in the conversation, in the order they were sent."""
        return (*(file for turn in self.history for file in turn.files), *self.files)

    @property
    def sent(self) -> Iterator[str]:
        """Every piece of text the caller sent, for counting."""
        if self.instructions:
            yield self.instructions
        for turn in self.history:
            yield turn.text
        yield self.question

    def asked(self) -> bytes:
        """What was asked, the same bytes for the same request however it was written down. How the
        answer is to be delivered is not in it: a resend may ask for a stream, or for less."""

        def files(found: tuple[File, ...]) -> list[list[str]]:
            return [
                [file.id.hex]
                if isinstance(file, Upload)
                else [file.filename, file.mime, hashlib.sha256(file.content).hexdigest()]
                for file in found
            ]

        return json.dumps(
            [
                self.experience.value,
                self.question,
                files(self.files),
                [[turn.role.value, turn.text, files(turn.files)] for turn in self.history],
                self.previous.hex if self.previous is not None else None,
                self.instructions,
                self.effort,
                list(self.options.skills),
                self.options.count,
            ]
        ).encode()


# ------------------------------------------------------------------- reading fields ---


async def read_json(request: Request) -> dict[str, Any]:
    """The request's body as an object, or a refusal that says what was wrong with it."""
    raw = await request.body()
    try:
        found = json.loads(raw)
    except ValueError:
        raise RefusedError(
            "The request body is not valid JSON. Send a JSON object with "
            "`content-type: application/json`."
        ) from None
    if not isinstance(found, dict):
        raise RefusedError("The request body must be a JSON object.")
    return found


def wrong(param: str, expected: str) -> NoReturn:
    raise RefusedError(f"`{param}` must be {expected}.", param=param)


def unsupported(param: str, message: str) -> NoReturn:
    raise RefusedError(message, param=param, code="unsupported_parameter")


def text_of(body: Mapping[str, Any], name: str, param: str | None = None) -> str | None:
    value = body.get(name)
    if value is not None and not isinstance(value, str):
        wrong(param or name, "a string")
    if isinstance(value, str):
        return clean(value, param or name)
    return None


def clean(value: str, param: str) -> str:
    """`value`, if it is text that can be stored and sent on: half of a surrogate pair is not, and
    neither is a NUL."""
    if "\x00" in value:
        raise RefusedError("The text holds a NUL character. Remove it.", param=param)
    try:
        value.encode()
    except UnicodeEncodeError:
        raise RefusedError(
            "The text holds half of a character. Send valid Unicode.", param=param
        ) from None
    return value


def flag(body: Mapping[str, Any], name: str) -> bool:
    value = body.get(name)
    if value is None:
        return False
    if not isinstance(value, bool):
        wrong(name, "true or false")
    return value


def bound(body: Mapping[str, Any], *names: str) -> int | None:
    for name in names:
        value = body.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            wrong(name, "a whole number of at least 1")
        return value
    return None


def object_of(value: object, param: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        wrong(param, "an object")
    return value


def list_of(value: object, param: str) -> list[Any]:
    if not isinstance(value, list):
        wrong(param, "a list")
    return value


def experience_of(body: Mapping[str, Any]) -> Experience:
    model = text_of(body, "model")
    if not model:
        raise RefusedError(
            f"`model` is required. Use one of: {', '.join(Experience)}.",
            param="model",
        )
    return named(model)


def options_of(body: Mapping[str, Any], experience: Experience) -> Options:
    raw = body.get(EXTENSION)
    if raw is None:
        return Options()
    found = object_of(raw, EXTENSION)
    for name in found:
        if name not in ("skills", "count"):
            clean(name, EXTENSION)
            raise RefusedError(
                f"`{EXTENSION}` has no option called `{name}`. It takes `skills` and `count`.",
                param=f"{EXTENSION}.{name}",
            )
    skills = found.get("skills")
    if skills is not None and (
        not isinstance(skills, list) or not all(isinstance(skill, str) for skill in skills)
    ):
        wrong(f"{EXTENSION}.skills", "a list of skill ids")
    for skill in skills or ():
        clean(skill, f"{EXTENSION}.skills")
    count = found.get("count")
    if count is not None:
        if experience not in CARDS:
            unsupported(
                f"{EXTENSION}.count",
                f"`{EXTENSION}.count` is how many cards to make. It goes with "
                f"`{Experience.FLASHCARDS}` and `{Experience.QUIZ}` only.",
            )
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_CARDS:
            wrong(f"{EXTENSION}.count", f"a whole number from 1 to {MAX_CARDS}")
    return Options(skills=tuple(dict.fromkeys(skills or ())), count=count)


def effort_of(value: object, param: str, experience: Experience) -> str | None:
    """A chosen level. Whether the plan may use it is the router's to say, where the plan is
    known."""
    if value is None:
        return None
    if not isinstance(value, str):
        wrong(param, "a string")
    if experience in CARDS or experience is Experience.WRITER:
        unsupported(param, f"`{experience}` has no reasoning levels. Leave `{param}` out.")
    return clean(value, param)


def no_tools(body: Mapping[str, Any], *, search: str) -> None:
    """Accept no tools, or the protocol's own web search; refuse anything the caller would have to
    run or to reach, because Eulen would never call it, and a tool it is told to use."""
    for index, tool in enumerate(list_of(body.get("tools") or [], "tools")):
        kind = object_of(tool, f"tools[{index}]").get("type")
        if not isinstance(kind, str) or not kind.startswith(search):
            unsupported(
                f"tools[{index}]",
                "Eulen brings its own tools and cannot call yours. Remove this one. Searching "
                "the web needs no tool: Eulen does it when the question calls for it.",
            )
    refuse_if_set(body, "mcp_servers", "Eulen brings its own tools. Leave `mcp_servers` out.")
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        choice = choice.get("type")
    if choice not in (None, "auto", "none"):
        unsupported(
            "tool_choice",
            "Eulen chooses its own tools, and none can be required. Leave `tool_choice` out, or "
            "send `auto` or `none`.",
        )


def refuse_if_set(body: Mapping[str, Any], name: str, message: str) -> None:
    """Refuse a field that asks for something. Its empty forms ask for nothing."""
    if body.get(name) not in (None, False, [], {}, "", 0):
        unsupported(name, message)


_DATA_URL: Final = re.compile(r"data:(?P<mime>[\w.+-]+/[\w.+-]+)?(?:;[^;,]+)*;base64,", re.ASCII)


def inline(
    data: str,
    param: str,
    *,
    mime: str | None = None,
    filename: str | None = None,
) -> Inline:
    """A file sent as base64, with or without a data URL's prefix.

    Its type is what the caller said, else what its name says."""
    if data.startswith(("http://", "https://")):
        remote(param)
    found = _DATA_URL.match(data)
    if found is not None:
        mime = found["mime"] or mime
        data = data[found.end() :]
    if mime is None and filename is not None:
        mime = mimetypes.guess_type(filename)[0]
    if mime is None:
        raise RefusedError(
            "The kind of this file is not given. Send it as `data:<type>;base64,<data>`, or give "
            "it a filename with an extension.",
            param=param,
        )
    try:
        content = base64.b64decode("".join(data.split()), validate=True)
    except (binascii.Error, ValueError):
        raise RefusedError("This is not valid base64.", param=param) from None
    if not content:
        raise RefusedError("This file is empty.", param=param)
    name = filename or f"file{mimetypes.guess_extension(mime) or ''}"
    return Inline(filename=name, mime=mime, content=content, param=param)


def remote(param: str) -> NoReturn:
    unsupported(
        param,
        "Files are not fetched from an address. Send the file as base64, or upload it with "
        "`POST /kit/v1/files` and send its id.",
    )


def upload(value: object, param: str) -> Upload:
    """A file by the id it was given at `POST /files`."""
    if isinstance(value, str):
        try:
            return Upload(id=uuid.UUID(hex=value.removeprefix(FILE_PREFIX)), param=param)
        except ValueError:
            pass
    raise RefusedError(
        "There is no file with this id. Use the `id` that `POST /kit/v1/files` returned.",
        param=param,
    )


def file_id(identifier: uuid.UUID) -> str:
    return f"{FILE_PREFIX}{identifier.hex}"


# ------------------------------------------------------------------ the conversation ---


@dataclass(frozen=True, slots=True)
class Conversation:
    question: str
    history: tuple[Turn, ...]
    files: tuple[File, ...]


def conversation(turns: Sequence[Turn], param: str) -> Conversation:
    """The question, and what was said before it.

    Everything the caller says after the last answer is one question: some clients send a message
    per paragraph or per file. Empty turns are dropped, because several clients keep a place for an
    answer that never came.

    Held to a length no conversation reaches, since all of it is stored: as many messages as a
    thread is opened with (`chat.kit_threads`), each as long as one in the app."""
    kept = [turn for turn in turns if turn.text.strip() or turn.files]
    if not kept:
        raise RefusedError(
            "There is no message to answer. Send at least one from the user.", param=param
        )
    if kept[-1].role is not Role.USER:
        raise RefusedError(
            "The last message must be from the user. Eulen cannot continue an answer that is "
            "already begun.",
            param=param,
        )
    for turn in kept:
        if len(turn.text) > MAX_MESSAGE_CHARACTERS:
            _too_long(f"One message holds at most {MAX_MESSAGE_CHARACTERS} characters.", param)
    if len(kept) > MAX_HISTORY_MESSAGES:
        _too_long(f"One request holds at most {MAX_HISTORY_MESSAGES} messages.", param)
    if sum(len(turn.text) for turn in kept) > MAX_HISTORY_CHARACTERS:
        _too_long(
            f"The messages of one request hold at most {MAX_HISTORY_CHARACTERS} characters in all.",
            param,
        )
    split = len(kept)
    while split and kept[split - 1].role is Role.USER:
        split -= 1
    question = "\n\n".join(turn.text for turn in kept[split:] if turn.text.strip())
    if not question:
        raise RefusedError(
            "The last message has files and no text. Say what to do with them.", param=param
        )
    return Conversation(
        question=question,
        history=tuple(kept[:split]),
        files=tuple(file for turn in kept[split:] for file in turn.files),
    )


def _too_long(limit: str, param: str) -> NoReturn:
    raise RefusedError(
        f"{limit} Send less, or the longer material as a file.",
        param=param,
        code=ErrorCode.CONTEXT_TOO_LARGE.value,
        status_code=413,
    )


def joined(parts: Iterable[str | None]) -> str | None:
    """Several instructions as one, in their order."""
    said = [part for part in parts if part and part.strip()]
    return "\n\n".join(said) or None


def instructions_of(parts: Iterable[str | None], param: str) -> str | None:
    """What the caller asks of the answer, refused past its bound rather than cut."""
    said = joined(parts)
    if said is not None and len(said) > caller.MAX_CHARACTERS:
        raise RefusedError(
            f"The instructions are longer than {caller.MAX_CHARACTERS} characters. Shorten them, "
            "or send the material they hold in a user message.",
            param=param,
            code=ErrorCode.CONTEXT_TOO_LARGE.value,
        )
    return said


def require_followable(ask: Ask, *, remedy: str) -> None:
    """Refuse a long experience on a connection that would sit silent for minutes."""
    if ask.experience in LONG and not ask.stream and not ask.background:
        raise RefusedError(
            f"`{ask.experience}` works for several minutes, longer than a silent connection "
            f"stays open. {remedy}",
            param="stream",
        )


__all__ = [
    "EXTENSION",
    "FILE_PREFIX",
    "Ask",
    "Conversation",
    "File",
    "Inline",
    "Options",
    "Role",
    "Turn",
    "Upload",
    "bound",
    "clean",
    "conversation",
    "effort_of",
    "experience_of",
    "file_id",
    "flag",
    "inline",
    "joined",
    "list_of",
    "no_tools",
    "object_of",
    "options_of",
    "read_json",
    "refuse_if_set",
    "remote",
    "require_followable",
    "text_of",
    "unsupported",
    "upload",
    "wrong",
]
