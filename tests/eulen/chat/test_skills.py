"""A chat turn and Eulen's skills, through the real routes (§15.4–§15.6, §32.112).

What is pinned is the whole path a skill takes in chat: the student attaches one, or the router
picks one for a category they left free; the one-per-category rule decides between them; the
skill's instruction reaches the answer's own call and nothing else — not the classification, not
the stored message; the answer and the student's message record what applied; an edit or a
regenerated answer carries the original's skills; and the next turn's router is told what the
previous answer followed. The library and intent-matching routes are read here too.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import httpx2
import pytest
from fastapi import FastAPI, status
from pydantic import ValidationError

from eulen.accounts.subscriptions import Tier
from eulen.agent.schemas import MAX_REQUEST_CHARACTERS, SkillMatchRequest
from eulen.chat.schemas import MAX_MESSAGE_CHARACTERS
from eulen.knowledge.routing import RoutingDecision
from eulen.services import skills as skill_library
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import frames, install
from tests.eulen.inference.conftest import (
    chunk_payload,
    completion_payload,
    stream_response,
    usage_payload,
)

TOKEN = "skills-student"
APA = skill_library.get("apa").body


def _provider(
    bodies: list[dict[str, Any]], routing: RoutingDecision
) -> Callable[[httpx.Request], httpx.Response]:
    """Streams every answer, answers the router's structured call with `routing`, and records
    every request body."""

    def respond(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content)
        bodies.append(body)
        if not body.get("stream"):
            if body.get("response_format") is not None:
                classified = completion_payload(content=routing.model_dump_json())
                return httpx.Response(200, json=classified)
            return httpx.Response(200, json=completion_payload(content="an auxiliary answer"))
        return stream_response(
            [
                chunk_payload(delta={"content": "An answer."}),
                chunk_payload(delta={}, finish_reason="stop"),
                chunk_payload(usage=usage_payload(prompt_tokens=120, completion_tokens=9)),
            ]
        )

    return respond


@pytest.fixture
async def student(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, subscribe: Any
) -> uuid.UUID:
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    user_id = uuid.UUID(response.json()["id"])
    await subscribe(user_id, Tier.PLUS)
    return user_id


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _send(
    api: httpx2.AsyncClient, thread: str, content: str, skills: list[str] | None = None
) -> httpx2.Response:
    body: dict[str, Any] = {"content": content}
    if skills is not None:
        body["skills"] = skills
    return await api.post(f"/v1/threads/{thread}/messages", json=body, headers=bearer(TOKEN))


async def _messages(api: httpx2.AsyncClient, thread: str) -> list[dict[str, Any]]:
    read = await api.get(f"/v1/threads/{thread}", headers=bearer(TOKEN))
    assert read.status_code == status.HTTP_200_OK, read.text
    messages: list[dict[str, Any]] = read.json()["messages"]
    return messages


def _streamed(bodies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [body for body in bodies if body.get("stream")]


def _classified(bodies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [body for body in bodies if not body.get("stream") and body.get("response_format")]


async def test_a_students_skill_reaches_the_answer_alone_and_both_messages_record_it(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)

    sent = await _send(api, thread, "Explain entropy.", ["apa"])

    assert sent.status_code == status.HTTP_200_OK, sent.text
    [answer] = _streamed(bodies)
    assert answer["messages"][-1]["content"] == f"{APA}\n\nExplain entropy."
    assert "tools" not in answer
    # The classification reads the student's words, never the instruction folded into them.
    assert all(APA not in json.dumps(body) for body in _classified(bodies))
    assert ("skills", {"skills": ["apa"]}) in frames(sent.text)
    user, assistant = await _messages(api, thread)
    assert user["content"] == "Explain entropy."
    assert (user["skills"], assistant["skills"]) == (["apa"], ["apa"])


async def test_the_router_picks_a_skill_for_a_category_the_student_left_free(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False, skills=["ieee"])))
    thread = await _thread(api)

    sent = await _send(api, thread, "Cite these papers in IEEE.")

    assert sent.status_code == status.HTTP_200_OK, sent.text
    [classification] = _classified(bodies)
    assert skill_library.MENU in classification["messages"][-2]["content"]
    [answer] = _streamed(bodies)
    assert answer["messages"][-1]["content"].startswith(skill_library.get("ieee").body)
    user, assistant = await _messages(api, thread)
    assert (user["skills"], assistant["skills"]) == ([], ["ieee"])


async def test_the_students_skill_holds_its_category_against_the_routers_pick(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False, skills=["apa"])))
    thread = await _thread(api)

    sent = await _send(api, thread, "Write the references.", ["mla"])

    assert sent.status_code == status.HTTP_200_OK, sent.text
    [answer] = _streamed(bodies)
    content = answer["messages"][-1]["content"]
    assert content.startswith(skill_library.get("mla").body)
    assert APA not in content
    _, assistant = await _messages(api, thread)
    assert assistant["skills"] == ["mla"]


@pytest.mark.parametrize(
    ("skills", "code", "details"),
    [
        (
            ["apa", "mla"],
            "skill_conflict",
            {"category": "citation_style", "skills": ["apa", "mla"]},
        ),
        (["vancouver"], "unknown_skill", {"skills": ["vancouver"]}),
    ],
)
async def test_a_bad_choice_is_refused_before_anything_is_stored(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    skills: list[str],
    code: str,
    details: dict[str, Any],
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)

    refused = await _send(api, thread, "Explain entropy.", skills)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["code"] == code
    assert refused.json()["error"]["details"] == details
    assert bodies == []
    assert await _messages(api, thread) == []


@pytest.mark.parametrize(
    ("skills", "kind", "place"),
    [
        (["apa"] * 9, "too_long", ["body", "skills"]),
        (["a" * 33], "string_too_long", ["body", "skills", 0]),
        ([""], "string_too_short", ["body", "skills", 0]),
    ],
)
async def test_a_list_past_its_bounds_is_refused_before_the_library_is_asked(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    student: uuid.UUID,
    skills: list[str],
    kind: str,
    place: list[str | int],
) -> None:
    """`SkillChoice`'s bounds: eight identifiers, each of one to 32 characters. A body past
    them is refused as malformed — never cut down to what fits — and nothing is stored."""
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)

    refused = await _send(api, thread, "Explain entropy.", skills)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    [problem] = refused.json()["detail"]
    assert (problem["type"], problem["loc"]) == (kind, place)
    assert bodies == []
    assert await _messages(api, thread) == []


async def test_a_list_at_its_bounds_reaches_the_library(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Eight identifiers of 32 characters are well-formed, so it is the library that answers:
    none of them is a skill."""
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)
    named = [f"{index}" * 32 for index in range(8)]

    refused = await _send(api, thread, "Explain entropy.", named)

    assert refused.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert refused.json()["error"]["code"] == "unknown_skill"
    assert refused.json()["error"]["details"] == {"skills": named}
    assert bodies == []


async def test_a_regenerated_answer_follows_the_original_messages_skills(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)
    assert (await _send(api, thread, "Explain entropy.", ["harvard"])).status_code == 200
    user, _ = await _messages(api, thread)

    again = await api.post(f"/v1/messages/{user['id']}/regenerate", headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_200_OK, again.text
    first, second = _streamed(bodies)
    harvard = skill_library.get("harvard").body
    assert first["messages"][-1]["content"].startswith(harvard)
    assert second["messages"][-1]["content"].startswith(harvard)
    messages = await _messages(api, thread)
    answers = [message for message in messages if message["role"] == "assistant"]
    assert answers[-1]["skills"] == ["harvard"]


async def test_an_edit_keeps_the_original_messages_skills(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)
    assert (await _send(api, thread, "Explain entropy.", ["turabian"])).status_code == 200
    user, _ = await _messages(api, thread)

    edited = await api.patch(
        f"/v1/messages/{user['id']}",
        json={"content": "Explain enthalpy."},
        headers=bearer(TOKEN),
    )

    assert edited.status_code == status.HTTP_200_OK, edited.text
    _, second = _streamed(bodies)
    assert second["messages"][-1]["content"] == (
        f"{skill_library.get('turabian').body}\n\nExplain enthalpy."
    )
    rewritten, answer = await _messages(api, thread)
    assert (rewritten["content"], rewritten["skills"], answer["skills"]) == (
        "Explain enthalpy.",
        ["turabian"],
        ["turabian"],
    )


async def test_the_next_turns_router_is_told_what_the_previous_answer_followed(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """Continuity is the router's judgement, given the facts (§15.5): the next message carries no
    skill of its own, and the classification it gets names the one the last answer followed."""
    bodies: list[dict[str, Any]] = []
    install(api_app, _provider(bodies, RoutingDecision(needs_retrieval=False)))
    thread = await _thread(api)
    assert (await _send(api, thread, "Cite these in APA.", ["apa"])).status_code == 200

    assert (await _send(api, thread, "Add two more references.")).status_code == 200

    first, second = _classified(bodies)
    assert "previous answer followed" not in first["messages"][-2]["content"]
    assert "previous answer followed apa" in second["messages"][-2]["content"]


async def test_the_library_is_served_in_the_students_language_without_any_instruction(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    english = await api.get("/v1/skills", headers=bearer(TOKEN))
    assert english.status_code == status.HTTP_200_OK
    category, method = english.json()["categories"]
    assert (category["id"], category["chat_only"]) == ("citation_style", False)
    assert [skill["id"] for skill in category["skills"]] == [
        skill.id for skill in skill_library.WORK_SKILLS
    ]
    assert (method["id"], method["chat_only"]) == ("study_method", True)
    assert [skill["id"] for skill in method["skills"]] == ["teach-back"]
    assert category["skills"][0]["name"] == "APA 7"
    assert APA not in english.text
    assert english.headers["content-language"] == "en"

    switched = await api.patch(
        "/v1/me/preferences", json={"preferred_language": "ar"}, headers=bearer(TOKEN)
    )
    assert switched.status_code == status.HTTP_200_OK, switched.text
    # The account's language decides, whatever the device asks for, and the response says so.
    response = await api.get("/v1/skills", headers={**bearer(TOKEN), "Accept-Language": "en"})
    arabic = response.json()
    assert arabic["categories"][0]["name"] == "أسلوب التوثيق"
    assert arabic["categories"][0]["skills"][0]["name"] == skill_library.get("apa").name.ar
    assert response.headers["content-language"] == "ar"


async def test_intent_matching_offers_the_styles_a_draft_names(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    matched = await api.post(
        "/v1/skills/match",
        json={"text": "please format the references in Harvard style, not APA"},
        headers=bearer(TOKEN),
    )

    assert matched.status_code == status.HTTP_200_OK
    assert matched.json() == {"skills": ["harvard"]}


async def test_intent_matching_answers_for_a_draft_longer_than_a_research_query(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The route was bounded as a research query is (12,000 characters), so a composer holding
    a pasted essay was answered `422` on every pause in typing — and offered no style for the
    draft where one matters most."""
    essay = "lorem ipsum dolor sit amet " * 2_000

    matched = await api.post(
        "/v1/skills/match",
        json={"text": f"{essay}\n\nFormat the references in APA."},
        headers=bearer(TOKEN),
    )

    assert len(essay) > 4 * MAX_REQUEST_CHARACTERS
    assert matched.status_code == status.HTTP_200_OK, matched.text
    assert matched.json() == {"skills": ["apa"]}


def test_a_draft_is_bounded_as_the_message_it_will_become() -> None:
    assert SkillMatchRequest(text="x" * MAX_MESSAGE_CHARACTERS).text
    with pytest.raises(ValidationError):
        SkillMatchRequest(text="x" * (MAX_MESSAGE_CHARACTERS + 1))
