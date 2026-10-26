"""A chat turn offers the model no tools, and this module is what says so (§8.7, §9.3).

Tool support exists end to end — `InferenceRequest.tools`, `count_tools`, the agent's tool
loop — but no chat request carries one. That is a *current* fact about the product, and an
unrecorded one: every estimator, reasoning-effort and metering measurement in `eval/` was
taken against tool-free prompts, and the wiring that would put a tool array on a chat call
is one keyword argument away in five modules with nothing stopping it.

Two assertions, and neither is redundant:

1. **What reached the wire.** A real turn, through the real route, sends no `tools` key —
   the claim as a provider would see it. This would stay green if a path this fixture does
   not drive started offering tools, which is why the second exists.
2. **Every construction site.** Chat's compaction, its corrective regeneration and the
   router are not all reachable from one route test, so the source tree is swept for
   `InferenceRequest(..., tools=...)` instead. Exactly one site may have it: the agent's
   tool loop, which chat never enters.

**If this fails because tool support is being added to chat deliberately**, that is the
signal working. §8.7 records tool-token accounting as `[OPEN — §33.1 item 11]`, conditional
on exactly that; update this module and that item together rather than widening the
assertion quietly.
"""

from __future__ import annotations

import ast
import json
import uuid
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI, status

from tests.conftest import REPOSITORY_ROOT, StubIdentityProvider, bearer
from tests.eulen.chat.conftest import answering, install
from tests.eulen.inference.conftest import Recorder

TOKEN = "tool-offering-student"

pytestmark = pytest.mark.usefixtures("answering_api")

SOURCE_ROOT = REPOSITORY_ROOT / "eulen"

THE_ONLY_TOOL_OFFERING_MODULE = "eulen/agent/toolloop.py"
"""Where `InferenceRequest` names `tools`: §12's agent loop, which chat never enters."""


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


async def _thread(api: httpx2.AsyncClient) -> str:
    created = await api.post("/v1/threads", headers=bearer(TOKEN))
    assert created.status_code == status.HTTP_201_CREATED
    identifier: str = created.json()["id"]
    return identifier


async def _ask(api: httpx2.AsyncClient, thread: str) -> None:
    answered = await api.post(
        f"/v1/threads/{thread}/messages",
        headers=bearer(TOKEN),
        json={"content": "What is mitosis?"},
    )
    assert answered.status_code == status.HTTP_200_OK


async def test_a_chat_turn_sends_the_provider_no_tools_key(
    api: httpx2.AsyncClient, api_app: FastAPI, student: uuid.UUID
) -> None:
    """The wire half: every request a real turn makes is tool-free.

    Asserted over *every* recorded request rather than only the streamed one, because the
    classification call is a chat request too and a tool array on it is just as much a
    part of what the provider counts. The streamed assertion is what keeps this from
    passing on a turn that made no provider call at all.
    """
    recorder = Recorder()
    install(api_app, answering(recorder=recorder))

    await _ask(api, await _thread(api))

    bodies = [json.loads(request.content) for request in recorder.requests]
    assert bodies, "the turn made no provider request"
    assert any(body.get("stream") for body in bodies), "no streamed generation reached the route"
    assert all("tools" not in body for body in bodies), [
        body["tools"] for body in bodies if "tools" in body
    ]


def _callee(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _tool_offering_requests() -> list[tuple[str, int]]:
    """Every `InferenceRequest(...)` under `eulen/` whose keywords include `tools`."""
    found: list[tuple[str, int]] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and _callee(node.func) == "InferenceRequest"
                and any(keyword.arg == "tools" for keyword in node.keywords)
            ):
                found.append((path.relative_to(REPOSITORY_ROOT).as_posix(), node.lineno))
    return found


def test_only_the_agent_loop_builds_a_request_that_offers_tools() -> None:
    """The source half, over all nineteen construction sites the tree holds."""
    assert SOURCE_ROOT.is_dir(), "a moved package would make this a passing test of nothing"

    found = _tool_offering_requests()

    assert [module for module, _ in found] == [THE_ONLY_TOOL_OFFERING_MODULE], found


def test_the_sweep_finds_a_tool_a_chat_module_offers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep's own discriminator, against a tree that does offer one.

    A scan that found nothing for every input would satisfy the assertion above for every
    repository, including one whose chat path sends a tool array. This plants exactly that
    module and requires it to be found, so the scan is proven to read the tree.
    """
    planted = tmp_path / "eulen"
    (planted / "chat").mkdir(parents=True)
    (planted / "chat" / "turn.py").write_text(
        "from eulen.inference.client import InferenceRequest\n"
        "request = InferenceRequest(messages=(), purpose=None, tools=())\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(f"{__name__}.SOURCE_ROOT", planted)
    monkeypatch.setattr(f"{__name__}.REPOSITORY_ROOT", tmp_path)

    assert [module for module, _ in _tool_offering_requests()] == ["eulen/chat/turn.py"]
