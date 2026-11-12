"""The auto-suggested Deep Research door (§12.2, blueprint §6.3; founder decision 2026-10-13).

The router's second threshold was computed on every entitled turn and then thrown away — the
`deep_research_score` reached `RoutingProvider.classify` and no reader, so the auto-suggested
door the blueprint decides on could not exist. It now crosses into the turn's own stream as
`deep_research_suggested`, the same shape as the course-context nudge: an event the client turns
into the prompt. It fires only where the tier can act on it (§12.4) — an Idle turn never carries
it, because the score is not even asked for there.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI, status

from eulen.accounts.subscriptions import Tier
from eulen.chat.streaming import EventKind
from eulen.knowledge.routing import RoutingDecision
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.chat.conftest import ANSWER, install, paused

TOKEN = "suggest-student"


def _events(body: str) -> list[tuple[str, dict[str, Any]]]:
    parsed: list[tuple[str, dict[str, Any]]] = []
    for frame in body.split("\n\n"):
        if not frame.strip():
            continue
        kind = ""
        payload: dict[str, Any] = {}
        for line in frame.splitlines():
            if line.startswith("event: "):
                kind = line.removeprefix("event: ")
            elif line.startswith("data: "):
                payload = json.loads(line.removeprefix("data: "))
        parsed.append((kind, payload))
    return parsed


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    thread_id: str = created.json()["id"]
    return thread_id


async def _send(api: httpx2.AsyncClient, thread_id: str, content: str) -> str:
    response = await api.post(
        f"/v1/threads/{thread_id}/messages", json={"content": content}, headers=bearer(TOKEN)
    )
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.text


async def _asked(api: httpx2.AsyncClient) -> list[str]:
    thread_id = await _thread(api)
    return [kind for kind, _ in _events(await _send(api, thread_id, "compare the theories"))]


async def _turn_with_score(api_app: FastAPI, api: httpx2.AsyncClient, score: float) -> list[str]:
    gate = asyncio.Event()
    gate.set()
    install(
        api_app,
        paused(
            gate,
            chunks=(ANSWER,),
            routing=RoutingDecision(needs_retrieval=False, deep_research_score=score),
        ),
    )
    return await _asked(api)


@pytest.mark.usefixtures("answering_api")
async def test_a_high_score_suggests_deep_research(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Any,
) -> None:
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    await subscribe(uuid.UUID(response.json()["id"]), Tier.PLUS)

    kinds = await _turn_with_score(api_app, api, 0.95)

    assert EventKind.DEEP_RESEARCH_SUGGESTED.value in kinds


@pytest.mark.usefixtures("answering_api")
async def test_a_low_score_does_not_suggest_deep_research(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
    subscribe: Any,
) -> None:
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    await subscribe(uuid.UUID(response.json()["id"]), Tier.PLUS)

    kinds = await _turn_with_score(api_app, api, 0.1)

    assert EventKind.DEEP_RESEARCH_SUGGESTED.value not in kinds


@pytest.mark.usefixtures("answering_api")
async def test_an_idle_turn_does_not_suggest_deep_research(
    api: httpx2.AsyncClient,
    api_app: FastAPI,
    identity: StubIdentityProvider,
) -> None:
    """§12.4: the door is offered only where it can be walked through, so a tier that cannot
    escalate never sees the prompt — even though its classification carries the field."""
    identity.issue(TOKEN, subject=f"{TOKEN}-{uuid.uuid4().hex}")
    await api.get("/v1/me", headers=bearer(TOKEN))

    kinds = await _turn_with_score(api_app, api, 0.95)

    assert EventKind.DEEP_RESEARCH_SUGGESTED.value not in kinds
