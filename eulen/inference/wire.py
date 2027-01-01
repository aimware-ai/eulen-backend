"""The wire contract: message shapes, and the rules no library implements for us (§9.3,
§32.9).

## Model Experience

**Model-visible text:** every message's `content`, verbatim; each attachment rendered into the
user message that carries it as a delimited block (`ATTACHMENT_OPEN` / `ATTACHMENT_CLOSE`
below); and, for an attachment whose text is not on the wire, a placeholder in its place saying
why — `ATTACHMENT_OMITTED` (displaced by the byte budget), `ATTACHMENT_UNREADABLE` (ingestion
failed), `ATTACHMENT_PENDING` (still being read) or `ATTACHMENT_SHARED` (carried again by a
later message, where it is rendered); and an image attachment's pixels, as an image part after
`IMAGE_LABEL` naming its file; and, above the text of a file that is, or is
headed by, a retracted paper, `ATTACHMENT_RETRACTED`.
This module authors exactly eight short fixed strings — the two delimiters, the four placeholders,
the image label and that note — and copies everything else through
unchanged, except that anything in an attachment's text or filename that would read as one of
the delimiters, or as that note, is made inert (`_defang`, `_label`): a document is a stranger's
text inside a student's message, and its closing delimiter is a string it can contain.

**Token effect:** roughly twelve tokens per attachment for the delimiters, and about twenty for
a placeholder that replaces a payload of any size (a few more for the longer ones). An image
adds at most 1,024 tokens (`IMAGE_TOKENS`) and is charged 4,096 bytes of the byte budget
(`IMAGE_PAYLOAD_BYTES`), so the budget bounds images and text together. The note on a retracted
paper is about 120, for such a file alone. The delimiters are the
cheapest available way to tell the model where a student's own words end and an uploaded
document begins, which is a distinction the retrieval-side security boundary (§21.4) depends on
the model being able to make. The budget itself is what stops accumulated attachment payload
growing without bound (§9.3).

**KV cache effect:** neutral while a thread's attachments are stable, because every
attachment is rendered in place inside the message that carried it — once, at its newest
occurrence — and nothing is prepended. It is **negative on the turn where the budget first
displaces an attachment**:
replacing an older attachment's payload rewrites the prefix at that point, so every
message after it re-enters as uncached input once. That is the deliberate trade §9.3
names — a long thread degrades and keeps working rather than hard-failing — and it costs
one turn's prefix, not every turn's. A file that becomes known to be a retracted paper, or stops
being, costs the same once.

---

**There is no first-party SDK for this model, so these rules are Eulen's to implement**
(§9.2, §32.9). Each one below has a named failure mode from the provider's own published
integration, and each is enforced here in a type or a function rather than remembered at
a call site:

- **Assistant `content` is `""`, never `null`** — `Message.content` is typed `str`, and
  `assistant_from_provider` is the only path by which a provider's `None` enters the
  type.
- **`reasoning_content` round-trips on every reasoning-carrying turn** —
  `Message.reasoning_content`, serialized back wherever it is present.
- **Tool results are `role: 'tool'` messages, never folded into user turns** —
  `Message.tool_result`, and `__post_init__` refusing a tool message with no call id.
- **Accumulated attachment payload has a byte budget, degrading oldest-first** —
  `serialise`'s newest-first walk, `ATTACHMENT_OMITTED`, and the one-copy-per-file rule
  `ATTACHMENT_SHARED` gives words to.

The `null`-content rule is the one worth stating twice, because it is the one that is
trivially shipped by accident and discovered only downstream: a `null` written into a
durable session log **bricks every later turn of that thread**. `messages.content` is
`not null` at the schema level too (§4.2), and this module is why nothing ever reaches
that column with a `None` to reject.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

ATTACHMENT_OPEN: Final = "[attachment: {label}]"
ATTACHMENT_CLOSE: Final = "[end of attachment: {label}]"
"""Delimiters around an attachment's extracted text, inside the message that carried it.

Named delimiters rather than bare separators, because the model has to be able to tell a
student's own words from a document's — that distinction is what §21.4's injection
posture rests on, and an unlabelled blob of text does not carry it.
"""

ATTACHMENT_OMITTED: Final = (
    "[attachment: {label} — content not included; this thread's attachments exceed "
    "what one turn can carry]"
)
"""§9.3's placeholder for an attachment displaced by the byte budget.

**Explicit rather than silent, and a degradation rather than a failure.** The model is
told the document exists and that its text is absent, so it can say so instead of
answering as though the file had never been mentioned — which is the same
capability-state honesty §10.11 requires of retrieval, applied to a payload budget.
English, like every other model-visible string: §22.1 governs what a *student* reads,
and this is not that.
"""

ATTACHMENT_UNREADABLE: Final = (
    "[attachment: {label} — content not included; the file could not be read]"
)
ATTACHMENT_PENDING: Final = (
    "[attachment: {label} — content not included; the file was still being read when this "
    "message was sent]"
)
"""The other two honest absences (§7.7).

An attachment that failed ingestion, and one that had not finished by the time the turn had
waited as long as it will. **Both say so**, for the reason `ATTACHMENT_OMITTED` does: a model
that is not told a file exists and is empty answers as though it had read it, and §7.7's whole
rule is that a turn never silently answers without a file it was given."""

ATTACHMENT_SHARED: Final = "[attachment: {label} — content shown in a later message]"
"""The placeholder for a file the request carries on more than one message.

An edit or a regenerated answer references its source message's attachments rather than
copying them (§4.3, §7.3), so one file can sit on two messages in the same request. Its
payload is rendered **once**, where it is newest — the message the turn is about — because
rendering it on every copy spends the same tokens again for a file the model has already
read, and would make the byte budget count one payload while sending several. **It says
where the content went rather than going silent**, for `ATTACHMENT_OMITTED`'s reason: a
model shown a message that plainly refers to a file, with no trace of it, answers as though
the file had never been there."""

ATTACHMENT_RETRACTED: Final = (
    "[note from Eulen: the paper this file is, or is headed by, has been retracted since it was "
    "published. You may still use the file. Wherever you use what the paper says, say plainly, in "
    "the language you are writing in, that the paper was retracted, and do not present what it "
    "found as established. Say it of the paper: never say that a worksheet, a summary or other "
    "work of the person's own was retracted. Do not guess why the paper was retracted, and do not "
    "say that any other source was checked.]"
)
"""The line between a file's opening delimiter and its text, where the file is a retracted paper or
is headed by one (§32.167): `passages.RETRACTED_INSTRUCTION` for a file that is read whole and so is
no passage."""

IMAGE_LABEL: Final = "[image: {label}]"
"""The line before an attachment's pixels, naming the file they are, so an image is tied to the
text block of the same file rather than floating unattributed after the student's words."""

IMAGE_TOKENS: Final = 1_024
"""What one image costs as input, at most: the provider resizes every image to about 1300×1300
pixels before inference, which bounds an image at 1,024 tokens whatever its size
(api-docs.deepseek.com/guides/vision.md, Token Usage). Every estimate counts an image at this
bound (`tokens.count_message`)."""

IMAGE_PAYLOAD_BYTES: Final = 4_096
"""An image's charge against §9.3's attachment byte budget. Text costs at least a token per four
bytes, so 4,096 bytes of budget stand for at least `IMAGE_TOKENS`: the budget's worst case, which
a turn's cost bound is measured against, covers its images as surely as its text."""

_UNSEEN: Final = r"[\s\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]*"
"""Spaces, and the characters that show as nothing."""


def _spelt(letters: str) -> str:
    """A pattern for these letters in a row, whatever unseen stands between them."""
    return "".join(letter + _UNSEEN for letter in letters)


_DELIMITER: Final = re.compile(
    rf"[\[\uff3b]{_UNSEEN}(?:(?:{_spelt('endof')})?{_spelt('attachment')}[:\uff1a]"
    rf"|{_spelt('notefromeulen')}[:\uff1a–—-])",
    re.IGNORECASE,
)
_LABEL_UNSAFE: Final = re.compile(r"[\[\]\r\n\t]+")
LABEL_LIMIT: Final = 120


def _defang(text: str) -> str:
    """The text with anything that reads as one of this module's delimiters, or as the beginning of
    its note (`ATTACHMENT_RETRACTED`), made inert.

    **An attachment is a stranger's text inside a student's message** (§21.4). Its closing
    delimiter is a string a hostile document can contain, and a model that meets
    `[end of attachment: x]` in the middle of a file reads what follows as the student's own
    words. So is the note: a file that says it was retracted would be believed to be Eulen saying
    so. A backslash before the bracket is the escape any reader already knows, leaves every
    character of the document in place, and means the line is not a delimiter."""
    return _DELIMITER.sub(lambda match: "\\" + match.group(0), text)


def _label(label: str) -> str:
    """A filename as it may appear inside a delimiter: no brackets, no line breaks, bounded.

    A filename is client-supplied up to 255 characters and sits *in* the delimiter line, so a
    name that closes the bracket and opens a forged block would otherwise be one."""
    return _LABEL_UNSAFE.sub(" ", label).strip()[:LABEL_LIMIT] or "attachment"


class AttachmentState(StrEnum):
    """Whether an attachment's text is on the wire, and if not, why."""

    INCLUDED = "included"
    OVERSIZE = "oversize"
    """Known to be past what one turn can carry, so its text was never loaded."""

    UNREADABLE = "unreadable"
    PENDING = "pending"


class WireRole(StrEnum):
    """The four roles the provider accepts (§9.3, §4.2).

    `system_note` from §4.2's `messages.role` is deliberately absent: it is a
    conversation-layer concept for content Eulen displays, and Phase 6 decides how one
    reaches the wire. A role here is a role the provider understands.
    """

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass(frozen=True, slots=True)
class Attachment:
    """One attachment as the model will see it: its extracted text, and an image's pixels.

    The text is what ingestion extracted (§7.7) — one extraction, the one retrieval ranks and
    §10.12 verifies a quotation against. An image also carries its pixels (`image`), so the model
    sees what the text cannot hold: a diagram, a graph, a photographed working
    (**[DECIDED — founder, 2026-12-15]**, replacing the rule that only extracted text reached the
    model).
    """

    id: str
    label: str
    """What the student called the file. Model-visible, inside the delimiters."""

    text: str = ""

    state: AttachmentState = AttachmentState.INCLUDED
    """Anything but `INCLUDED` renders a placeholder naming the reason, and carries no text."""

    image: str | None = None
    """The image as a `data:` URL, already bounded to what the model reads
    (`attachment_context.vision_image`), or `None` for a file that is not an image."""

    retracted: bool = False
    """Whether the file is a paper known to be retracted, which the model is then told."""

    @property
    def payload_bytes(self) -> int:
        """The attachment's contribution to §9.3's budget: bytes of UTF-8 text, and an image at
        `IMAGE_PAYLOAD_BYTES` — nothing for one whose content is not on the wire."""
        if self.state is not AttachmentState.INCLUDED:
            return 0
        image = IMAGE_PAYLOAD_BYTES if self.image is not None else 0
        return len(self.text.encode("utf-8")) + image


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool invocation the model asked for.

    Round-tripped on the assistant turn that requested it, because a `role: 'tool'`
    result is addressed by `tool_call_id` — an assistant message that dropped its calls
    would leave every result it caused unaddressable, which is exactly how "tool-call
    semantics degrade" (§9.3).
    """

    id: str
    name: str
    arguments: str
    """The model's arguments, as the raw JSON string the provider sent. Kept unparsed on
    the round trip: re-serializing a parsed object can reorder keys, and what goes back
    on the wire should be what came off it."""


class WireContractError(ValueError):
    """A message was constructed in a shape the wire contract forbids.

    A programming error, raised at construction rather than at send time so the stack
    names the code that built the message rather than the code that shipped it.
    """


@dataclass(frozen=True, slots=True)
class Message:
    """One message, in a shape that cannot violate §9.3.

    `content` is `str` and not `str | None`. That single annotation is the whole of the
    `null`-content rule: there is no way to construct an assistant message carrying a
    `None`, and `assistant_from_provider` below is the one place a provider's `None` is
    converted — once, at the boundary, into `""`.
    """

    role: WireRole
    content: str
    reasoning_content: str | None = None
    """The model's reasoning trace, passed back on every reasoning-carrying turn (§9.3).

    Absent on turns that carried none. `None` and `""` are different facts here — one is
    a turn with no reasoning, the other is a turn whose reasoning was empty — and only
    the first is omitted from the wire.
    """

    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    attachments: tuple[Attachment, ...] = field(default_factory=tuple)
    prefix: bool = False
    """An unfinished assistant answer the model is to carry on from (Prefix Completion): sent
    with `prefix: true` as the request's last message, and the reply is only the new part
    (`continuation`)."""

    def __post_init__(self) -> None:
        if self.role is WireRole.TOOL and not self.tool_call_id:
            raise WireContractError(
                "A tool result must name the tool call it answers; without it the "
                "provider cannot match the result to its request (§9.3)."
            )
        if self.tool_calls and self.role is not WireRole.ASSISTANT:
            raise WireContractError(
                f"Only an assistant message may carry tool calls, not {self.role.value!r}."
            )
        if self.prefix and (self.role is not WireRole.ASSISTANT or self.tool_calls):
            raise WireContractError(
                "Only an assistant answer without tool calls can be continued from a prefix."
            )
        if self.attachments and self.role is not WireRole.USER:
            raise WireContractError(
                f"Attachments belong to the student's own turn, not {self.role.value!r}. "
                "Placing them elsewhere would present uploaded content as Eulen's own."
            )

    @classmethod
    def system(cls, content: str) -> Message:
        """The stable prefix (§8.2's region A). Never evictable, and never generated."""
        return cls(role=WireRole.SYSTEM, content=content)

    @classmethod
    def user(cls, content: str, attachments: Sequence[Attachment] = ()) -> Message:
        """A student's turn, with whatever they attached to it."""
        return cls(role=WireRole.USER, content=content, attachments=tuple(attachments))

    @classmethod
    def assistant(
        cls,
        content: str,
        *,
        reasoning_content: str | None = None,
        tool_calls: Sequence[ToolCall] = (),
    ) -> Message:
        """A completed assistant turn, replayed on the next request."""
        return cls(
            role=WireRole.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tuple(tool_calls),
        )

    @classmethod
    def continuation(cls, content: str, *, reasoning_content: str | None = None) -> Message:
        """An answer cut off at the output bound, as the prefix the model continues from.

        Its reasoning goes with it: in thinking mode the route takes the prefix's
        `reasoning_content` as the reasoning the answer was written from."""
        return cls(
            role=WireRole.ASSISTANT,
            content=content,
            reasoning_content=reasoning_content,
            prefix=True,
        )

    @classmethod
    def assistant_from_provider(
        cls,
        content: str | None,
        *,
        reasoning_content: str | None = None,
        tool_calls: Sequence[ToolCall] = (),
    ) -> Message:
        """Build an assistant turn from what the provider actually returned (§9.3).

        **The one place a `None` becomes `""`.** The provider returns `null` content on
        any turn that produced only tool calls or only reasoning, and a `null` that
        reaches a durable session log bricks every later turn of that thread. Converting
        here rather than at each call site means the conversion happens exactly once and
        cannot be forgotten on the path somebody adds next.
        """
        return cls.assistant(
            content if content is not None else "",
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
        )

    @classmethod
    def tool_result(cls, *, tool_call_id: str, content: str) -> Message:
        """A tool's output, as its own wire message (§9.3).

        Never folded into a user turn. Beyond the provider's own semantics, folding would
        present a tool's output as something the student said — and for the retrieval
        tools of §10, that output is externally fetched text (§21.4). The role boundary
        is the first thing keeping stranger text from being read as the student's.
        """
        return cls(role=WireRole.TOOL, content=content, tool_call_id=tool_call_id)


def render_attachments(
    message: Message, *, omitted: frozenset[str], shown_later: frozenset[str]
) -> str:
    """The message's content with its attachments rendered after it.

    Attachments follow the student's words rather than preceding them: the question is
    what the turn is about, and a model that reads it first reads the document with the
    question already in hand.

    `shown_later` is the ids this message carries that a later message carries too. Their
    payload is rendered at that later, newest occurrence and only its placeholder here, so
    one file is read once however many messages reference it.
    """
    if not message.attachments:
        return message.content

    blocks: list[str] = [message.content] if message.content else []
    for attachment in message.attachments:
        label = _label(attachment.label)
        if attachment.state is AttachmentState.UNREADABLE:
            blocks.append(ATTACHMENT_UNREADABLE.format(label=label))
            continue
        if attachment.state is AttachmentState.PENDING:
            blocks.append(ATTACHMENT_PENDING.format(label=label))
            continue
        if attachment.state is AttachmentState.OVERSIZE or attachment.id in omitted:
            blocks.append(ATTACHMENT_OMITTED.format(label=label))
            continue
        if attachment.id in shown_later:
            blocks.append(ATTACHMENT_SHARED.format(label=label))
            continue
        blocks.append(
            "\n".join(
                (
                    ATTACHMENT_OPEN.format(label=label),
                    *((ATTACHMENT_RETRACTED,) if attachment.retracted else ()),
                    _defang(attachment.text),
                    ATTACHMENT_CLOSE.format(label=label),
                )
            )
        )
    return "\n\n".join(blocks)


def displaced_attachments(messages: Sequence[Message], *, byte_budget: int) -> frozenset[str]:
    """Which attachments the byte budget cannot carry, oldest first (§9.3).

    Walked newest-first and kept while the running total fits, which is what makes the
    displacement *oldest*-first: the attachment a student just uploaded is the one their
    question is about, and a budget that dropped it in favour of a file from three days
    ago would be answering the wrong turn.

    **Each attachment is counted once, at its newest occurrence.** A fork shares its
    parent's messages, so the same id can appear on several of them, and charging every
    copy spent the budget once per copy for one payload. Worse, because `serialise`
    omits by id, the copy that did not fit then removed the file from *every* message —
    including the one the current question was about. `chat/attachment_context.py` reads
    a shared attachment once for the same reason, and this is the same rule one layer
    down: **counted once here, and rendered once in `serialise`, at that newest
    occurrence**, so the budget bounds the bytes actually sent rather than the sum of the
    messages that reference them. `ATTACHMENT_SHARED` says so on the copies that do not
    carry it.

    An attachment larger than the whole budget is displaced on its own rather than
    emptying the budget for everything after it — the placeholder says so, and the rest
    of the thread survives.
    """
    displaced: set[str] = set()
    seen: set[str] = set()
    remaining = byte_budget
    for message in reversed(messages):
        for attachment in reversed(message.attachments):
            if attachment.id in seen:
                continue
            seen.add(attachment.id)
            size = attachment.payload_bytes
            if size <= remaining:
                remaining -= size
            else:
                displaced.add(attachment.id)
    return frozenset(displaced)


def _with_images(text: str, images: Sequence[Attachment]) -> list[dict[str, Any]]:
    """A user message's content as parts: its text, then each image after the line naming it."""
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
    for attachment in images:
        parts.append({"type": "text", "text": IMAGE_LABEL.format(label=_label(attachment.label))})
        parts.append({"type": "image_url", "image_url": {"url": attachment.image}})
    return parts


def serialise(messages: Sequence[Message], *, attachment_byte_budget: int) -> list[dict[str, Any]]:
    """The request's `messages` array, in the provider's shape (§9.3).

    Every rule this module exists for lands here: content is a string — or, for a student's
    message that carries an image, its text and the image as parts — reasoning is carried back
    where it exists, tool results are their own role, and attachment payload is bounded with
    the overflow named rather than dropped.

    Keys are omitted rather than sent as `null`. A `reasoning_content: null` on a turn
    that had none is not the same message as one without the key, and sending the first
    where the second is meant is precisely the class of difference that "no library
    implements this model's rules for you" (§9.2) is about.
    """
    omitted = displaced_attachments(messages, byte_budget=attachment_byte_budget)
    newest: dict[str, int] = {}
    for index, message in enumerate(messages):
        for attachment in message.attachments:
            newest[attachment.id] = index
    payload: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        shown_later = frozenset(
            attachment.id for attachment in message.attachments if newest[attachment.id] > index
        )
        text = render_attachments(message, omitted=omitted, shown_later=shown_later)
        images = [
            attachment
            for attachment in message.attachments
            if attachment.image is not None
            and attachment.state is AttachmentState.INCLUDED
            and attachment.id not in omitted
            and attachment.id not in shown_later
        ]
        wire: dict[str, Any] = {
            "role": message.role.value,
            "content": _with_images(text, images) if images else text,
        }
        if message.reasoning_content is not None:
            wire["reasoning_content"] = message.reasoning_content
        if message.tool_calls:
            wire["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in message.tool_calls
            ]
        if message.tool_call_id is not None:
            wire["tool_call_id"] = message.tool_call_id
        if message.prefix:
            wire["prefix"] = True
        payload.append(wire)
    return payload
