"""A grounded turn end to end: routed, retrieved, verified, cited (§10, §29.3).

**The point of these tests is that §10.12's guarantee holds through the whole stack**, not
just in `citations.py`. A fabricated quote must be caught *and never reach the student*,
which on a streaming surface means the answer is buffered until verification passes — so
the assertions are about what the SSE stream actually emitted, not only about what the
verifier returned.

The provider is answered in-process by a `MockTransport`, exactly as the other route tests
do (§29.3): everything else — the real authorization dependency, the real database, the
real Redis-backed stream, admission, metering, assembly, retrieval — is the code the
application runs.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select, text, update

from eulen.accounts.models import User
from eulen.accounts.subscriptions import Tier
from eulen.chat import service
from eulen.chat.models import Generation, Message, MessageCitation, MessageRole, Thread
from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime
from eulen.chat.schemas import MAX_SCOPE_IDS, ScopeRequest
from eulen.knowledge import corpus, passages, retraction, retrieval
from eulen.knowledge.external.credibility import CredibilityStore
from eulen.knowledge.models import (
    CapabilityState,
    CorpusChunk,
    CorpusDocument,
    DocumentKind,
    NotCheckedReason,
    RetrievalEvent,
)
from eulen.knowledge.routing import RoutingDecision
from eulen.knowledge.sources import ALWAYS_CONSULTED, SourceKind, SourceOutcome, SourceRequest
from tests.conftest import bearer
from tests.eulen.chat.conftest import frames, install
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

PASSAGE = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei."
)


def responding(
    *, routing: RoutingDecision, answers: list[str]
) -> Callable[[httpx2.Request], httpx2.Response]:
    """A provider that classifies, then answers — and re-answers on the corrective retry.

    One transport for both call shapes, because that is how the real endpoint behaves: the
    router's structured call is a non-streamed request and the generation is a streamed
    one, and the corrective regeneration (§10.12) is a second non-streamed request. Popping
    from `answers` is what lets a test say "fail verification, then pass".
    """

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            if body.get("response_format") is not None:
                return httpx2.Response(
                    200,
                    json=completion_payload(
                        content=routing.model_dump_json(),
                    ),
                )
            # The corrective regeneration (§10.12), or the router's JSON-object fallback.
            return httpx2.Response(200, json=completion_payload(content=answers.pop(0)))
        payload = [chunk_payload(delta={"content": answers.pop(0)})]
        payload.append(chunk_payload(delta={}, finish_reason="stop"))
        payload.append(chunk_payload(usage=usage_payload(prompt_tokens=400, completion_tokens=20)))
        return stream_response(payload)

    return respond


async def _corpus(runtime: ChatRuntime, *, page: int = 41) -> uuid.UUID:
    async with runtime.database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="Introduction to Cell Biology",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        chunk = await corpus.add_chunk(
            session,
            document,
            body=PASSAGE,
            order_index=0,
            page=page,
            bbox={"top": 0.1, "left": 0.1, "width": 0.5, "height": 0.05},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        return chunk.id


async def _events(runtime: ChatRuntime) -> list[RetrievalEvent]:
    async with runtime.database.session() as session:
        found = await session.execute(select(RetrievalEvent))
        return list(found.scalars().all())


async def _citations(runtime: ChatRuntime) -> list[MessageCitation]:
    async with runtime.database.session() as session:
        found = await session.execute(select(MessageCitation))
        return list(found.scalars().all())


@pytest.fixture
async def grounded(api_app: FastAPI) -> AsyncIterator[FastAPI]:
    """The application with a corpus, a classifier that says "retrieve", and a truthful
    answer."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=['It says "separates the chromosomes" [1, p. 41].'],
        ),
    )
    await _corpus(runtime)
    yield api_app


async def _thread(api: httpx2.AsyncClient, token: str) -> str:
    created = await api.post("/v1/threads", headers=bearer(token))
    assert created.status_code == status.HTTP_201_CREATED
    return str(created.json()["id"])


async def _on_plus(api: httpx2.AsyncClient, subscribe: Any, token: str) -> None:
    """Put this student on Plus, for a test of more than one turn: Idle's allowance is one."""
    me = await api.get("/v1/me", headers=bearer(token))
    await subscribe(uuid.UUID(me.json()["id"]), Tier.PLUS)


# ------------------------------------------------------------------ the happy path ---


async def test_a_grounded_turn_cites_a_verified_passage(
    api: httpx2.AsyncClient, grounded: FastAPI, identity: Any
) -> None:
    identity.issue("grounded-1", email="grounded1@example.edu.jo")
    thread = await _thread(api, "grounded-1")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-1"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert answered.status_code == status.HTTP_200_OK
    kinds = [kind for kind, _ in frames(answered.text)]
    assert "grounding" in kinds
    assert "done" in kinds

    runtime = getattr(grounded.state, STATE_ATTRIBUTE)
    stored = await _citations(runtime)
    assert len(stored) == 1
    assert stored[0].verified
    assert stored[0].page == 41


async def test_the_citation_is_returned_with_its_document_and_rectangle(
    api: httpx2.AsyncClient, grounded: FastAPI, identity: Any
) -> None:
    """§6.2's promise, as the client reads it: the passage, not just a title."""
    identity.issue("grounded-2", email="grounded2@example.edu.jo")
    thread = await _thread(api, "grounded-2")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-2"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("grounded-2"))
    assistant = [message for message in detail.json()["messages"] if message["role"] == "assistant"]

    assert assistant[-1]["citations"]
    citation = assistant[-1]["citations"][0]
    assert citation["document_title"] == "Introduction to Cell Biology"
    assert citation["page"] == 41
    assert citation["bbox"]["width"] == 0.5


async def test_an_answer_already_given_says_that_its_paper_was_retracted_since(
    api: httpx2.AsyncClient, grounded: FastAPI, identity: Any
) -> None:
    """§32.166. Read when the conversation is, so an answer from before the retraction says it."""
    identity.issue("grounded-9", email="grounded9@example.edu.jo")
    thread = await _thread(api, "grounded-9")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-9"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    async def said() -> list[bool]:
        detail = await api.get(f"/v1/threads/{thread}", headers=bearer("grounded-9"))
        return [
            citation["source_retracted"]
            for message in detail.json()["messages"]
            for citation in message["citations"]
        ]

    assert await said() == [False]
    async with getattr(grounded.state, STATE_ATTRIBUTE).database.session() as session:
        await session.execute(update(CorpusDocument).values(source_name="doi:10.1/gone"))
        await CredibilityStore().set_retracted(session, ["10.1/gone"], now=datetime.now(UTC))

    assert await said() == [True]


@pytest.mark.parametrize("asks", ["select 1 / 0", "select pg_sleep(60)"])
async def test_a_conversation_is_read_where_its_papers_cannot_be_looked_up(
    api: httpx2.AsyncClient,
    grounded: FastAPI,
    identity: Any,
    monkeypatch: pytest.MonkeyPatch,
    asks: str,
) -> None:
    async def broken(session: Any, *_: object, **__: object) -> None:
        await session.execute(text(asks))

    identity.issue("grounded-10", email="grounded10@example.edu.jo")
    thread = await _thread(api, "grounded-10")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-10"),
        json={"content": "How does mitosis separate chromosomes?"},
    )
    async with getattr(grounded.state, STATE_ATTRIBUTE).database.session() as session:
        await session.execute(update(CorpusDocument).values(source_name="doi:10.1/gone"))
    monkeypatch.setattr(retraction, "look_up", broken)

    async with asyncio.timeout(15):
        detail = await api.get(f"/v1/threads/{thread}", headers=bearer("grounded-10"))

    assert detail.status_code == 200
    [citation] = [each for m in detail.json()["messages"] for each in m["citations"]]
    assert citation["source_retracted"] is False


async def test_one_answers_citations_are_stored_in_the_order_its_markers_appear(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """§10.12's order is the answer's own, and `created_at` cannot express it.

    Both spans quote the same passage, so both verify and the answer needs no second
    document to have two sources. Every citation of one answer is written in one
    transaction, so the whole set shares that instant exactly; the stored `ordinal` is what
    says which marker came first — and it must be the marker's position, not the
    database's.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [1, p. 41] and "identical sets" [1, p. 41].'
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("ordered", email="ordered@example.edu.jo")
    thread = await _thread(api, "ordered")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("ordered"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    async with runtime.database.session() as session:
        found = await session.execute(select(MessageCitation).order_by(MessageCitation.ordinal))
        stored = list(found.scalars().all())

    assert [citation.quote for citation in stored] == [
        "separates the chromosomes",
        "identical sets",
    ]
    assert [citation.ordinal for citation in stored] == [0, 1]

    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("ordered"))
    assistant = [message for message in detail.json()["messages"] if message["role"] == "assistant"]
    assert [citation["quote"] for citation in assistant[-1]["citations"]] == [
        "separates the chromosomes",
        "identical sets",
    ], "the sources beneath the answer are in the order its markers appear"


async def test_a_bare_number_spends_no_ordinal_and_is_never_stored(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A number with no quotation in front of it is not a source, so it takes no ordinal.

    `extract` reads a marker only where it follows a quotation — the quote-only rule a
    student is shown — so a `[2]` written after a paraphrase is neither verified nor stored.
    It must not spend an ordinal either: numbering every marker in the text would number the
    two sources this answer does quote 0 and 2, leaving the exported list with a gap where a
    passage nobody quoted used to be.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [1, p. 41]. '
                'A paraphrase follows [2]. Then "identical sets" [1, p. 41].'
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("bare", email="bare@example.edu.jo")
    thread = await _thread(api, "bare")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("bare"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    async with runtime.database.session() as session:
        found = await session.execute(select(MessageCitation).order_by(MessageCitation.ordinal))
        stored = list(found.scalars().all())

    assert [citation.quote for citation in stored] == [
        "separates the chromosomes",
        "identical sets",
    ]
    assert [citation.ordinal for citation in stored] == [0, 1], (
        "the bare [2] neither earns a row nor leaves a hole between the two that do"
    )

    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("bare"))
    assistant = [message for message in detail.json()["messages"] if message["role"] == "assistant"]
    assert [citation["quote"] for citation in assistant[-1]["citations"]] == [
        "separates the chromosomes",
        "identical sets",
    ]


async def test_a_numbered_reference_list_keeps_only_the_labels_it_can_prove(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A reference list's label survives where a verified quotation carries its number and the
    line names that passage (founder decision 2026-11-13, §32.112). The entry for a source the
    answer never quoted keeps its words and loses its number."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [1, p. 41].\n\nReferences\n'
                '[1] "Introduction to cell biology," p. 41.\n[2] "A source it never quoted."'
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("labels", email="labels@example.edu.jo")
    thread = await _thread(api, "labels")

    sent = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("labels"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert sent.status_code == status.HTTP_200_OK, sent.text
    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("labels"))
    assistant = [message for message in detail.json()["messages"] if message["role"] == "assistant"]
    assert assistant[-1]["content"] == (
        'It says "separates the chromosomes" [1, p. 41].\n\nReferences\n'
        '[1] "Introduction to cell biology," p. 41.\n "A source it never quoted."'
    )
    assert [citation["quote"] for citation in assistant[-1]["citations"]] == [
        "separates the chromosomes"
    ]


def _utf16_slice(content: str, start: int, end: int) -> str:
    """`content.slice(start, end)` as a JavaScript client computes it."""
    return content.encode("utf-16-le")[start * 2 : end * 2].decode("utf-16-le")


async def test_each_marker_in_the_answer_names_its_verified_source(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """`citation_markers` through the real route: the stored answer's markers, at UTF-16 offsets
    into `content`, each naming the row beneath the answer. The same span quoted twice is one
    row, so both markers name it; the reference list's label is not a marker."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                '🧬 It says "separates the chromosomes" [1, p. 41], into "identical sets" [1]; '
                'again, "separates the chromosomes" [1, p. 41].\n\nReferences\n'
                '[1] "Introduction to cell biology," p. 41.'
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("markers", email="markers@example.edu.jo")
    thread = await _thread(api, "markers")

    sent = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("markers"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert sent.status_code == status.HTTP_200_OK, sent.text
    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("markers"))
    messages = detail.json()["messages"]
    question, answer = messages[-2], messages[-1]
    assert question["role"] == "user"
    assert question["citation_markers"] == []
    assert answer["role"] == "assistant"
    ids = [citation["id"] for citation in answer["citations"]]
    assert [citation["quote"] for citation in answer["citations"]] == [
        "separates the chromosomes",
        "identical sets",
    ]
    markers = answer["citation_markers"]
    assert [
        _utf16_slice(answer["content"], marker["start"], marker["end"]) for marker in markers
    ] == ["[1, p. 41]", "[1]", "[1, p. 41]"]
    assert [marker["citation_ids"] for marker in markers] == [[ids[0]], [ids[1]], [ids[0]]]
    assert markers[0]["start"] == answer["content"].index("[1, p. 41]") + 1, (
        "the emoji in front is two UTF-16 units and one code point"
    )


async def test_an_answer_released_uncited_has_no_markers(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A second failed verification releases the answer with every marker stripped and no
    verified row, so nothing is left to point at."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "words the passage never held" [1, p. 41].',
                'It still says "words the passage never held" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("uncited", email="uncited@example.edu.jo")
    thread = await _thread(api, "uncited")

    sent = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("uncited"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert sent.status_code == status.HTTP_200_OK, sent.text
    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("uncited"))
    answer = detail.json()["messages"][-1]
    assert answer["content"] == 'It still says "words the passage never held".'
    assert answer["citations"] == []
    assert answer["citation_markers"] == []


async def test_every_consulted_and_skipped_rung_is_recorded(
    api: httpx2.AsyncClient, grounded: FastAPI, identity: Any
) -> None:
    """§10.1.1 requirement 3. Without the skipped rungs, a quality regression from a
    silently unavailable source is indistinguishable from a model regression."""
    identity.issue("grounded-3", email="grounded3@example.edu.jo")
    thread = await _thread(api, "grounded-3")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-3"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    runtime = getattr(grounded.state, STATE_ATTRIBUTE)
    events = await _events(runtime)

    assert {event.source for event in events} >= {"book_library", "academic", "web_search"}
    assert {event.state.value for event in events} >= {"ok", "not_checked"}


async def test_an_outside_search_is_not_told_the_name_a_classifier_wrote(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The topic and the English terms are written by a model that reads the conversation, and
    the web is asked the topic (§32.162)."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(
                needs_retrieval=True,
                detected_language="en",
                scope_hint="mitosis notes for Sara Ahmad",
                retrieval_terms=["mitosis", "Sara Ahmad"],
            ),
            answers=["Two nuclei."],
        ),
    )
    identity.issue("grounded-names", email="grounded.names@example.edu.jo")
    thread = await _thread(api, "grounded-names")
    async with runtime.database.session() as session:
        owner = await session.scalar(
            select(User)
            .join(Thread, Thread.user_id == User.id)
            .where(Thread.id == uuid.UUID(thread))
        )
        assert owner is not None
        owner.display_name = "Sara Ahmad"
    asked: list[SourceRequest] = []

    async def search(request: SourceRequest) -> SourceOutcome:
        asked.append(request)
        return SourceOutcome(source=SourceKind.ACADEMIC, rung=0, state=CapabilityState.EMPTY)

    academic = next(
        each.source
        for each in runtime.knowledge.registry.ordered()
        if each.kind is SourceKind.ACADEMIC
    )
    monkeypatch.setattr(academic, "available", lambda: True)
    monkeypatch.setattr(academic, "_source", SimpleNamespace(kind=academic.kind, search=search))

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-names"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    request, again = asked
    assert request.query == "How does mitosis separate chromosomes?"
    assert request.hint == "mitosis notes for"
    assert request.translated_terms == ("mitosis",)
    assert (request.thread_id, request.typed) == (uuid.UUID(thread), request.query)
    # The second attempt is in the terms alone (§32.161), and they held the name too.
    assert (again.query, again.hint) == ("mitosis", None)


@pytest.mark.parametrize(
    ("named", "eligible", "required"),
    [
        ([], None, set()),
        ([SourceKind.ACADEMIC], {SourceKind.ACADEMIC, SourceKind.WEB_SEARCH}, set()),
        ([SourceKind.WEB_SEARCH], {SourceKind.WEB_SEARCH}, {SourceKind.WEB_SEARCH}),
    ],
)
async def test_every_turn_that_retrieves_may_ask_the_web(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: Any,
    monkeypatch: pytest.MonkeyPatch,
    named: list[SourceKind],
    eligible: set[SourceKind] | None,
    required: set[SourceKind],
) -> None:
    """§32.161: whatever the router left out, and even where stored material fills the answer if
    the router named it. The student's switch is the web rung's own to respect."""
    install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, sources=named, detected_language="en"),
            answers=["An answer."],
        ),
    )
    asked: list[dict[str, Any]] = []
    real = retrieval.descend

    async def descend(*args: Any, **kwargs: Any) -> retrieval.Grounding:
        asked.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(retrieval, "descend", descend)
    identity.issue("web-turn", email="webturn@example.edu.jo")
    thread = await _thread(api, "web-turn")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("web-turn"),
        json={"content": "Who won the final yesterday?"},
    )

    [walk] = asked
    assert (None if walk["eligible"] is None else set(walk["eligible"])) == eligible
    assert set(walk["required"]) == required


async def test_the_detected_language_is_stored_on_the_students_message(
    api: httpx2.AsyncClient, grounded: FastAPI, identity: Any
) -> None:
    """§7.8: input language is stored per message and feeds language-specific retrieval and
    the per-language citation-failure rate, and nothing else."""
    from eulen.chat.models import Message, MessageRole

    identity.issue("grounded-4", email="grounded4@example.edu.jo")
    thread = await _thread(api, "grounded-4")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("grounded-4"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    runtime = getattr(grounded.state, STATE_ATTRIBUTE)
    async with runtime.database.session() as session:
        found = await session.execute(select(Message).where(Message.role == MessageRole.USER))
        student_message = found.scalars().first()

    assert student_message is not None
    assert student_message.detected_language == "en"


# ------------------------------------------------------- §10.12 through the stack ---


async def test_a_number_without_a_quotation_never_reaches_the_student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """Founder decision 2026-10-23: a number follows only a quotation. The verified quotation
    keeps its number; the number after the paraphrase is gone from every frame, and so is the
    space before it."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=['It says "separates the chromosomes" [1, p. 41], and then it rests [1].'],
        ),
    )
    await _corpus(runtime)
    identity.issue("bare-marker", email="baremarker@example.edu.jo")
    thread = await _thread(api, "bare-marker")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("bare-marker"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    # Read from the decoded deltas: each frame's data is JSON, so the quotation's own quotes
    # arrive escaped in the raw body.
    told = "".join(str(data["text"]) for kind, data in frames(answered.text) if kind == "delta")
    assert told == 'It says "separates the chromosomes" [1, p. 41], and then it rests.'
    assert "rests [1]" not in answered.text
    stored = await _citations(runtime)
    assert [row.verified for row in stored] == [True]


async def test_a_fabricated_citation_never_reaches_the_student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """§29.2's named test, asserted where it matters: on the wire.

    The first answer quotes words the passage does not contain; the corrective regeneration
    quotes words it does. What the student receives must be the second answer, and the
    fabricated span must appear in no frame of the stream.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "mitosis takes exactly four hours" [1].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("fabricated", email="fabricated@example.edu.jo")
    thread = await _thread(api, "fabricated")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("fabricated"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "four hours" not in answered.text
    assert "separates the chromosomes" in answered.text


async def test_a_fabricated_quote_in_a_page_range_never_reaches_the_student(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The form the parser used to skip (`pp. 41–42`) is checked, corrected once, and never
    streamed: a range is a page claim, not prose."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "mitosis takes exactly four hours" [1, pp. 41–42].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("range", email="range@example.edu.jo")
    thread = await _thread(api, "range")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("range"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "four hours" not in answered.text
    assert "pp. 41–42" not in answered.text
    assert "separates the chromosomes" in answered.text


async def test_a_marker_the_parser_cannot_read_is_corrected_before_release(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The quotation is true and the citation is unreadable. Fail-closed means the unreadable
    marker is a violation, not silence: the answer is corrected once and the marker never
    reaches the student."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [1, ch. 3].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("unreadable", email="unreadable@example.edu.jo")
    thread = await _thread(api, "unreadable")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("unreadable"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "ch. 3" not in answered.text
    assert "separates the chromosomes" in answered.text


async def test_a_run_cites_every_source_it_names(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """`[1]–[2]` names two sources; the second does not exist in this corpus, so the run is a
    violation and the corrected answer replaces it."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [1]–[2].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("run", email="run@example.edu.jo")
    thread = await _thread(api, "run")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("run"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "[2]" not in answered.text
    assert "separates the chromosomes" in answered.text


async def test_a_second_violation_degrades_to_an_uncited_answer(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """§10.12's terminal state: an explicitly uncited answer rather than a fabricated
    citation. The claim survives; the attribution does not."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "mitosis takes four hours" [1].',
                'It still says "mitosis takes four hours" [1].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("degraded", email="degraded@example.edu.jo")
    thread = await _thread(api, "degraded")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("degraded"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "[1]" not in answered.text
    stored = await _citations(runtime)
    assert stored and not any(citation.verified for citation in stored)


async def test_an_answer_released_uncited_shows_no_source_even_for_a_span_that_verified(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """One span verifies and one never does, twice: the answer is released uncited, so the
    span that verified must not survive as a verified citation the thread would render."""
    answer = 'It "separates the chromosomes" [1, p. 41] and "takes four hours" [1].'
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[answer, answer],
        ),
    )
    await _corpus(runtime)
    identity.issue("mixed", email="mixed@example.edu.jo")
    thread = await _thread(api, "mixed")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("mixed"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert "[1" not in answered.text
    stored = await _citations(runtime)
    assert [citation.quote for citation in stored] == ["takes four hours"]
    assert not any(citation.verified for citation in stored)


async def test_a_failed_span_is_recorded_so_the_rate_can_be_monitored(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """§25.3 monitors the verification failure rate, and a table holding only successes
    would report zero forever.

    **Both attempts count.** The first answer's quotation is the failure that caused the
    regeneration; keeping only the corrected answer's rows would record the recovery and
    hide the evidence, which is the one thing the rate exists to catch.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "not in the passage" [1].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("recorded", email="recorded@example.edu.jo")
    thread = await _thread(api, "recorded")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("recorded"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    stored = await _citations(runtime)
    assert sorted((citation.quote, citation.verified) for citation in stored) == [
        ("not in the passage", False),
        ("separates the chromosomes", True),
    ]


async def _sources_beneath_the_answer(
    api: httpx2.AsyncClient, thread: str, token: str
) -> list[str]:
    """The quotes the thread read shows under the latest answer, in the order it shows them."""
    detail = await api.get(f"/v1/threads/{thread}", headers=bearer(token))
    assistant = [message for message in detail.json()["messages"] if message["role"] == "assistant"]
    return [citation["quote"] for citation in assistant[-1]["citations"]]


async def test_a_source_the_corrected_answer_dropped_is_not_shown_beneath_it(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A span that verified only in an answer the student never saw is not a source.

    The first answer quotes one span that verifies and one that does not, so it is
    regenerated; the corrected answer cites a different span. The failure stays recorded for
    §25.3. The span that verified in the discarded answer is no claim the released answer
    makes, and a `verified` row for it would put a source beneath the answer for words the
    answer does not contain — the reason `citations.withdrawn` drops verified spans too.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "identical sets" [1, p. 41] and "not in the passage" [1].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("dropped", email="dropped@example.edu.jo")
    thread = await _thread(api, "dropped")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("dropped"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    stored = await _citations(runtime)
    assert sorted((citation.quote, citation.verified) for citation in stored) == [
        ("not in the passage", False),
        ("separates the chromosomes", True),
    ]
    assert await _sources_beneath_the_answer(api, thread, "dropped") == [
        "separates the chromosomes"
    ]


async def test_after_a_regeneration_the_sources_follow_the_released_answer_s_order(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The order beneath an answer is the released answer's own, not the order spans were
    first checked in.

    "identical sets" is checked first, in the discarded answer, and cited second in the
    corrected one. The sources must follow the corrected answer's markers, so the released
    answer's spans are numbered before any earlier attempt's failure.
    """
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "identical sets" [1, p. 41] and "not in the passage" [1].',
                'It says "separates the chromosomes" [1, p. 41] and "identical sets" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("reordered", email="reordered@example.edu.jo")
    thread = await _thread(api, "reordered")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("reordered"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    async with runtime.database.session() as session:
        found = await session.execute(select(MessageCitation).order_by(MessageCitation.ordinal))
        stored = [(row.quote, row.verified, row.ordinal) for row in found.scalars().all()]
    assert stored == [
        ("separates the chromosomes", True, 0),
        ("identical sets", True, 1),
        ("not in the passage", False, 2),
    ]
    assert await _sources_beneath_the_answer(api, thread, "reordered") == [
        "separates the chromosomes",
        "identical sets",
    ]


@pytest.mark.parametrize(
    ("label", "answers"),
    [
        ("verified first time", ['It says "separates the chromosomes" [1, p. 41].']),
        (
            "regenerated once",
            [
                'It says "not in the passage at all" [1].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    ],
)
async def test_the_corrective_regeneration_is_not_charged_to_the_student(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: Any,
    label: str,
    answers: list[str],
) -> None:
    """§18.9 Group B: the corrective regeneration is Eulen's own error rather than the
    student's request, so it moves no bucket.

    **Asserted as an equality between two turns rather than as an absolute number**, and
    that shape is the point: a turn's settled tokens legitimately include the router's
    (§9.4 rule 2 charges it to the triggering turn), so an absolute
    figure would encode how many auxiliary calls a turn happens to make. What must be true
    is narrower and stronger — a turn that regenerated settles at *exactly* what a turn
    that did not settles at, because only the accepted generation is the student's.
    """
    from eulen.accounts.metering import CreditLedgerEntry

    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=list(answers),
        ),
    )
    await _corpus(runtime)
    token = f"platform-{len(answers)}"
    identity.issue(token, email=f"platform{len(answers)}@example.edu.jo")
    thread = await _thread(api, token)

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer(token),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    async with runtime.database.session() as session:
        found = await session.execute(select(CreditLedgerEntry))
        entries = list(found.scalars().all())

    assert len(entries) == 1
    # The router (700) plus the accepted generation (20). The regeneration's own 700 is
    # platform-borne and appears in neither figure.
    assert entries[0].usage_output_tokens == 720


async def test_a_regeneration_that_fails_still_returns_an_answer(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A failed corrective regeneration is not a failed turn (§10.12).

    The first answer exists and the student asked a question that was, in fact, answered —
    so §10.12's terminal state, an explicitly uncited answer, is a better outcome than an
    error. The fabricated citation is still stripped; only the attribution is lost.
    """

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream"):
            if body.get("response_format") is not None:
                return httpx2.Response(
                    200,
                    json=completion_payload(
                        content=RoutingDecision(
                            needs_retrieval=True, detected_language="en"
                        ).model_dump_json()
                    ),
                )
            # The corrective regeneration: the provider refuses it.
            return httpx2.Response(503, json={"error": "unavailable"})
        return stream_response(
            [
                chunk_payload(delta={"content": 'It says "not in the passage" [1].'}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=400, completion_tokens=20)),
            ]
        )

    runtime = install(api_app, respond)
    await _corpus(runtime)
    identity.issue("regen-fail", email="regenfail@example.edu.jo")
    thread = await _thread(api, "regen-fail")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("regen-fail"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    kinds = [kind for kind, _ in frames(answered.text)]
    assert "done" in kinds
    assert "error" not in kinds
    assert "[1]" not in answered.text
    assert "not in the passage" in answered.text


async def test_stop_is_heard_while_an_answer_is_being_corrected(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The corrective regeneration is as long a wait as the answer was, and Stop ends any wait
    (§7.9). What was written is the student's, without the citations nothing had proved yet."""
    correcting, never = asyncio.Event(), asyncio.Event()
    written = responding(
        routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
        answers=['It says "not in the passage" [1].'],
    )

    async def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if not body.get("stream") and body.get("response_format") is None:
            correcting.set()
            await never.wait()
        return written(request)

    runtime = install(api_app, respond)
    await _corpus(runtime)
    identity.issue("stop-correcting", email="stopcorrecting@example.edu.jo")
    thread = await _thread(api, "stop-correcting")

    sending = asyncio.create_task(
        api.post(
            f"/v1/threads/{thread}/messages",
            headers=bearer("stop-correcting"),
            json={"content": "How does mitosis separate chromosomes?"},
        )
    )
    async with asyncio.timeout(30):
        await correcting.wait()
        async with runtime.database.session() as session:
            generation_id = (await session.execute(select(Generation.id))).scalars().one()
        await api.post(f"/v1/generations/{generation_id}/cancel", headers=bearer("stop-correcting"))
        answered = await sending

    assert frames(answered.text)[-1][0] == "stopped"
    assert "[1]" not in answered.text
    assert "not in the passage" in answered.text


async def test_a_citation_to_a_passage_that_was_never_retrieved_stores_no_row(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """An invented passage number has no chunk to reference, so there is no row to write —
    and a `message_citations` row with a null chunk would be a row nothing could render or
    verify later. The failure is still counted, in the log line `_enforce` emits."""
    runtime = install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=[
                'It says "separates the chromosomes" [9].',
                'It says "separates the chromosomes" [1, p. 41].',
            ],
        ),
    )
    await _corpus(runtime)
    identity.issue("invented", email="invented@example.edu.jo")
    thread = await _thread(api, "invented")

    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("invented"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    stored = await _citations(runtime)

    assert [citation.verified for citation in stored] == [True]


# ----------------------------------------------------------- when nothing grounds it ---


async def test_a_turn_that_retrieves_nothing_still_answers(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """§10.1.1: no source's absence is a failure. The corpus is empty, every rung reports
    honestly, and the turn answers."""
    install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=True, detected_language="en"),
            answers=["I could not find this in the material available to me."],
        ),
    )
    identity.issue("empty", email="empty@example.edu.jo")
    thread = await _thread(api, "empty")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("empty"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    assert answered.status_code == status.HTTP_200_OK
    assert "done" in [kind for kind, _ in frames(answered.text)]


async def test_an_ungrounded_turn_streams_without_buffering(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A conversational turn is not grounded, so §10.12 has nothing to verify and §7.5's
    streaming is unchanged — no `grounding` event, and the deltas arrive as produced."""
    install(
        api_app,
        responding(
            routing=RoutingDecision(needs_retrieval=False),
            answers=["Happy to help."],
        ),
    )
    identity.issue("casual", email="casual@example.edu.jo")
    thread = await _thread(api, "casual")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("casual"),
        json={"content": "thanks, that helped"},
    )

    kinds = [kind for kind, _ in frames(answered.text)]
    assert "grounding" not in kinds
    assert "delta" in kinds


def _searching_once(
    answers: list[str], prompts: list[str]
) -> Callable[[httpx2.Request], httpx2.Response]:
    """A provider whose classifier asks for a search on the first turn and on no later one, and
    which keeps the text of every answer's prompt."""
    plain = responding(routing=RoutingDecision(needs_retrieval=False), answers=answers)
    searching = responding(
        routing=RoutingDecision(needs_retrieval=True, detected_language="en"), answers=answers
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if body.get("stream"):
            prompts.append(
                "\n".join(str(message.get("content", "")) for message in body["messages"])
            )
        return (plain if prompts else searching)(request)

    return respond


async def test_a_follow_up_about_a_cited_source_has_the_source_in_front_of_it(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, subscribe: Any
) -> None:
    """The passage was sent on the turn that found it and on no other, so a question about it one
    message later was answered from the answer. It is read back, and can be cited again."""
    prompts: list[str] = []
    runtime = install(
        api_app,
        _searching_once(
            [
                'It says "separates the chromosomes" [1, p. 41].',
                'Into "two identical sets in two nuclei" [1, p. 41].',
            ],
            prompts,
        ),
    )
    await _corpus(runtime)
    identity.issue("again", email="again@example.edu.jo")
    await _on_plus(api, subscribe, "again")
    thread = await _thread(api, "again")
    path = f"/v1/threads/{thread}/messages"
    await api.post(
        path,
        headers=bearer("again"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    answered = await api.post(
        path, headers=bearer("again"), json={"content": "How many sets of chromosomes result?"}
    )

    assert "grounding" in [kind for kind, _ in frames(answered.text)]
    assert PASSAGE in prompts[1]
    assert await _sources_beneath_the_answer(api, thread, "again") == [
        "two identical sets in two nuclei"
    ]


async def test_a_follow_up_about_nothing_cited_carries_no_passage(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, subscribe: Any
) -> None:
    """Keeping evidence is not showing it: a thank you costs what it always did, and streams."""
    prompts: list[str] = []
    runtime = install(
        api_app,
        _searching_once(
            ['It says "separates the chromosomes" [1, p. 41].', "You are welcome."], prompts
        ),
    )
    await _corpus(runtime)
    identity.issue("polite", email="polite@example.edu.jo")
    await _on_plus(api, subscribe, "polite")
    thread = await _thread(api, "polite")
    path = f"/v1/threads/{thread}/messages"
    await api.post(
        path,
        headers=bearer("polite"),
        json={"content": "How does mitosis separate chromosomes?"},
    )

    answered = await api.post(path, headers=bearer("polite"), json={"content": "thanks a lot!"})

    kinds = [kind for kind, _ in frames(answered.text)]
    assert "grounding" not in kinds
    assert "delta" in kinds
    assert PASSAGE not in prompts[1]


async def test_a_long_thread_still_has_the_words_its_summary_lost(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, subscribe: Any
) -> None:
    """Past the threshold the model is sent notes and the tail. A figure the notes left out is in
    the prompt when the student asks about it, and only then."""
    prompts: list[str] = []
    answers = ["Working on: the cohort study.", "It was 4.7 nanograms.", "You are welcome."]

    def respond(request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        if body.get("stream"):
            prompts.append(
                "\n".join(str(message.get("content", "")) for message in body["messages"])
            )
        return responding(routing=RoutingDecision(needs_retrieval=False), answers=answers)(request)

    runtime = install(api_app, respond)
    identity.issue("long", email="long@example.edu.jo")
    await _on_plus(api, subscribe, "long")
    thread = await _thread(api, "long")
    async with runtime.database.session() as session:
        row = await session.get(Thread, uuid.UUID(thread))
        assert row is not None
        tip: Message | None = None
        for index in range(50):
            tip = await service.append(
                session,
                row,
                role=MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT,
                content={
                    8: "What cortisol cutoff does the cohort study use?",
                    9: "The cohort study sets the cortisol cutoff at 4.7 nanograms.",
                }.get(index, f"filler {index}"),
                parent=tip,
                author=row.user_id,
            )
    path = f"/v1/threads/{thread}/messages"

    await api.post(
        path, headers=bearer("long"), json={"content": "Remind me of the cortisol cutoff"}
    )
    await api.post(path, headers=bearer("long"), json={"content": "thanks!"})

    assert "Working on: the cohort study." in prompts[0]
    assert "Message 10, your answer:\nThe cohort study sets" in prompts[0]
    assert "filler 2" not in prompts[0]
    assert "Message 10, your answer:" not in prompts[1]


async def test_an_ungrounded_turn_records_no_retrieval_events(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """Five `not_checked` rows about a decision nobody acted on would make §25.3's
    distribution mostly noise about greetings."""
    runtime = install(
        api_app,
        responding(routing=RoutingDecision(needs_retrieval=False), answers=["Happy to help."]),
    )
    identity.issue("casual2", email="casual2@example.edu.jo")
    thread = await _thread(api, "casual2")
    await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("casual2"),
        json={"content": "thanks"},
    )

    assert await _events(runtime) == []


async def test_the_same_words_are_classified_again_only_beneath_another_answer(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any, subscribe: Any
) -> None:
    """An answer regenerated stands where the first did, so its message is not classified twice.
    The same words sent after that answer ask about it, and are another question (§10.2)."""
    answered = responding(
        routing=RoutingDecision(needs_retrieval=False), answers=["Once.", "Twice.", "Again."]
    )
    classifications = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal classifications
        body: dict[str, Any] = json.loads(request.content)
        classifications += body.get("response_format") is not None
        return answered(request)

    install(api_app, respond)
    identity.issue("explain", email="explain@example.edu.jo")
    await _on_plus(api, subscribe, "explain")
    thread = await _thread(api, "explain")
    path = f"/v1/threads/{thread}/messages"
    words = {"content": "explain that again"}
    await api.post(path, headers=bearer("explain"), json=words)
    detail = await api.get(f"/v1/threads/{thread}", headers=bearer("explain"))
    asked = detail.json()["messages"][0]["id"]

    regenerated = await api.post(f"/v1/messages/{asked}/regenerate", headers=bearer("explain"))
    beneath_the_same = classifications
    sent = await api.post(path, headers=bearer("explain"), json=words)

    assert (regenerated.status_code, sent.status_code) == (200, 200)
    assert (beneath_the_same, classifications) == (1, 2)


# ------------------------------------------------------------------------ scope ---


async def test_a_scope_naming_a_retrieval_tier_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """Phase 7's verification item, at the API boundary. §10.6 accepts visible object
    identifiers only, and `ScopeKind` has three members and no fourth — so this is a
    validation failure rather than a check somebody has to remember to write."""
    install(
        api_app,
        responding(routing=RoutingDecision(needs_retrieval=False), answers=["Fine."]),
    )
    identity.issue("scoped", email="scoped@example.edu.jo")
    thread = await _thread(api, "scoped")

    refused = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("scoped"),
        json={
            "content": "anything",
            "scope": {"kind": "book_library", "ids": [str(uuid.uuid4())]},
        },
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_scope_with_no_ids_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """A turn scoped to nothing retrieves nothing while reading as deliberately narrowed."""
    install(
        api_app,
        responding(routing=RoutingDecision(needs_retrieval=False), answers=["Fine."]),
    )
    identity.issue("scoped2", email="scoped2@example.edu.jo")
    thread = await _thread(api, "scoped2")

    refused = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("scoped2"),
        json={"content": "anything", "scope": {"kind": "attachment", "ids": []}},
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_a_scope_naming_more_objects_than_the_bound_is_refused(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """`ScopeRequest.ids` is bounded: an unbounded list was a request-sized query nothing
    judged. The bound itself is accepted; one past it is a validation error."""
    install(
        api_app,
        responding(routing=RoutingDecision(needs_retrieval=False), answers=["Fine."]),
    )
    identity.issue("scoped-many", email="scoped-many@example.edu.jo")
    thread = await _thread(api, "scoped-many")
    too_many = [str(uuid.uuid4()) for _ in range(MAX_SCOPE_IDS + 1)]

    refused = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("scoped-many"),
        json={"content": "anything", "scope": {"kind": "library_item", "ids": too_many}},
    )

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    at_the_bound = ScopeRequest.model_validate(
        {"kind": "library_item", "ids": too_many[:MAX_SCOPE_IDS]}
    )
    assert len(at_the_bound.ids) == MAX_SCOPE_IDS


async def test_course_context_scope_is_accepted(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """The one non-identifier token §10.6 admits, and it takes no ids."""
    install(
        api_app,
        responding(routing=RoutingDecision(needs_retrieval=False), answers=["Fine."]),
    )
    identity.issue("scoped3", email="scoped3@example.edu.jo")
    thread = await _thread(api, "scoped3")

    accepted = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("scoped3"),
        json={"content": "anything", "scope": {"kind": "course_context"}},
    )

    assert accepted.status_code == status.HTTP_200_OK


async def test_a_turn_about_a_named_file_searches_it_and_nothing_else(
    api: httpx2.AsyncClient, api_app: FastAPI, identity: Any
) -> None:
    """Naming a file says where the answer is to come from (§10.6). The classifier is shown only
    the words, and took these for conversation."""
    respond = responding(
        routing=RoutingDecision(needs_retrieval=False),
        answers=['It says "separates the chromosomes" [1, p. 41].'],
    )
    asked: list[bytes] = []

    def keeping(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.content)
        return respond(request)

    runtime = install(api_app, keeping)
    chunk_id = await _corpus(runtime)
    async with runtime.database.session() as session:
        chunk = await session.get(CorpusChunk, chunk_id)
        assert chunk is not None
    identity.issue("named", email="named@example.edu.jo")
    thread = await _thread(api, "named")

    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer("named"),
        json={
            "content": "And the chromosomes?",
            "scope": {"kind": "library_item", "ids": [str(chunk.document_id)]},
        },
    )

    assert "grounding" in [kind for kind, _ in frames(answered.text)]
    assert [citation.verified for citation in await _citations(runtime)] == [True]
    outside = {
        event.source: event.not_checked_reason
        for event in await _events(runtime)
        if event.source not in ALWAYS_CONSULTED
    }
    assert outside.keys() >= {"academic", "web_search"}
    assert set(outside.values()) == {NotCheckedReason.SCOPE_EXCLUDED}
    answering = [json.loads(body) for body in asked if json.loads(body).get("stream")]
    told = "\n".join(str(message["content"]) for message in answering[0]["messages"])
    assert passages.MISSING_FROM_FILES in told
    assert passages.UNANSWERED_PART not in told


async def test_a_chunk_written_with_a_bbox_keeps_its_page(
    api_app: FastAPI,
) -> None:
    """The schema's check constraint, exercised through the write path rather than asserted
    about it: `page` and `bbox` travel together or not at all (§10.4)."""
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    chunk_id = await _corpus(runtime, page=7)

    async with runtime.database.session() as session:
        chunk = await session.get(CorpusChunk, chunk_id)

    assert chunk is not None
    assert chunk.page == 7
    assert chunk.bbox is not None
