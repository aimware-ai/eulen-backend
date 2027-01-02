"""Every way the Eulen Kit says no (§16.7): in the envelope of the protocol it was asked in, with
what to change, and without the name of anything Eulen is made with."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import Any, Final
from unittest.mock import AsyncMock, patch

import anthropic
import httpx2
import openai
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from eulen.accounts import copy as app_copy
from eulen.accounts.dependencies import STATE_ATTRIBUTE
from eulen.accounts.errors import ErrorCode
from eulen.accounts.models import Language, User
from eulen.accounts.subscriptions import Tier
from eulen.inference import client as inference
from eulen.inference.client import InferenceError, failure_of
from eulen.kit import chat_completions, messages, responses, runners
from eulen.kit.envelopes import MESSAGES, Fault, Protocol, body, fault, headers
from eulen.kit.models import Experience
from eulen.kit.progress import Narrator
from eulen.kit.sources import titled
from eulen.knowledge.external.pacing import KNOWN_VENDORS
from tests.eulen.kit.conftest import Kit, add_paper
from tests.eulen.kit.test_answers import CITED, script_council, script_research

VENDORS: Final = frozenset(KNOWN_VENDORS) - {"core"} | {
    *("openrouter", "deepseek", "qwen", "cohere", "mistral", "gemini", "gpt", "claude", "llama"),
    *("anthropic", "openai", "exa.ai", "azure", "google", "aws", "cloudflare", "turnstile", "r2"),
    *("railway", "supabase", "clerk", "workos", "stripe", "dodo", "resend", "tinybird", "sentry"),
    *("redis", "postgres", "sqlalchemy", "asyncpg", "pydantic", "fastapi", "starlette", "uvicorn"),
    *("docling", "grobid", "assemblyai", "deepgram", "whisper", "httpx", "arq", "langfuse"),
    *("semantic scholar", "web of science", "scopus", "unpaywall", "eulen-storage"),
}
INTERNAL: Final = re.compile(
    r"§|\bprovider|\bvendor|\bupstream|traceback|\.py\b|\bchunk|\bcorpus|"
    r"\beulen\.(accounts|agent|chat|data|inference|kit|knowledge|services|workspace)\b|"
    r"\bembedding|\brerank|\bretriev",
    re.IGNORECASE,
)
NAMED: Final = re.compile(
    "|".join(rf"(?<![a-z]){re.escape(name)}(?![a-z])" for name in sorted(VENDORS)), re.IGNORECASE
)

APP_COPY: Final = tuple(
    text for text in vars(app_copy).values() if isinstance(text, app_copy.LocalisedText)
)


def assert_says_nothing(said: str) -> None:
    """Nothing in `said` names a service Eulen uses, or a part of Eulen nobody outside it knows."""
    for pattern in (NAMED, INTERNAL):
        found = pattern.search(said)
        assert found is None, f"{found[0]!r} in {said}"


def _inference_failures() -> Iterator[type[InferenceError]]:
    for found in vars(inference).values():
        if isinstance(found, type) and issubclass(found, InferenceError):
            yield found


class TestNoFailureNamesAnything:
    @pytest.mark.parametrize("code", list(ErrorCode))
    @pytest.mark.parametrize("protocol", list(Protocol))
    def test_of_eulens_codes(self, protocol: Protocol, code: ErrorCode) -> None:
        found = fault(code.value)
        assert_says_nothing(json.dumps([body(protocol, found, "ref"), headers(found)]))

    @pytest.mark.parametrize("failure", list(_inference_failures()), ids=lambda kind: kind.__name__)
    @pytest.mark.parametrize("protocol", list(Protocol))
    def test_of_an_answers_failures(
        self, protocol: Protocol, failure: type[InferenceError]
    ) -> None:
        code, _ = failure_of(failure.__new__(failure))
        found = fault(code.value)
        assert_says_nothing(json.dumps(body(protocol, found, "ref")))
        assert found.status >= 400

    @pytest.mark.parametrize("code", list(ErrorCode))
    def test_nor_hands_on_what_the_app_says_to_a_person(self, code: ErrorCode) -> None:
        """Whose sentence speaks of a screen, in the language the key's owner chose there."""
        found = fault(code.value, status_code=400, details={"reason": "the app's own words"})
        assert found.message and "the app's own words" not in found.message
        for copy in APP_COPY:
            assert found.message not in (copy.en, copy.ar)
        assert found.message.isascii(), "a caller who did not choose Arabic is not given it"

    async def test_nor_the_language_its_owner_reads_eulen_in(
        self, kit: Kit, subscribe: Callable[..., Awaitable[Any]]
    ) -> None:
        async with kit.runtime.database.session() as session:
            await session.execute(update(User).values(preferred_language=Language.AR))
        await subscribe(kit.user_id, Tier.IDLE)
        answer = await kit.http.get(
            "/kit/v1/models", headers=kit.headers | {"accept-language": "en"}
        )
        assert answer.status_code == 403
        assert answer.json()["error"]["message"].isascii()

    def test_of_the_kits_own_words(self) -> None:
        for message in MESSAGES.values():
            assert_says_nothing(message)


@pytest.mark.parametrize("code", list(ErrorCode))
@pytest.mark.parametrize("status", [400, 403, 409, 429, 503])
def test_what_says_to_come_back_never_says_not_to(code: ErrorCode, status: int) -> None:
    """`retry-after` and `x-should-retry: false` go together only where the wait is long."""
    sent = headers(fault(code.value, status_code=status))
    if "retry-after" in sent and "x-should-retry" in sent:
        assert code in (ErrorCode.WINDOW_EXHAUSTED, ErrorCode.COST_CEILING_REACHED)


@pytest.mark.parametrize("found", [runners._FIRST_STOPPED, runners._in_use().fault])
@pytest.mark.parametrize("client", [openai.AsyncOpenAI, anthropic.AsyncAnthropic])
async def test_the_protocols_clients_send_a_resend_again(client: Any, found: Fault) -> None:
    """Both retry a `409` unless they are told not to."""
    answered = iter(
        [
            httpx2.Response(
                found.status, json=body(Protocol.OPENAI, found, "r"), headers=headers(found)
            ),
            httpx2.Response(200, json={"data": []}),
        ]
    )
    asked = client(
        api_key="k",
        base_url="http://kit",
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda _request: next(answered))
        ),
    )
    with patch("asyncio.sleep", AsyncMock()), patch("anyio.sleep", AsyncMock()) as slept:
        assert (await asked.models.list()).data == []
    assert slept.await_args is not None
    assert slept.await_args.args[0] >= (found.retry_after or 0) * 0.75


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/kit/v1/responses/resp_1"),
        ("GET", "/kit/v1/responses/resp_1/input_items"),
        ("GET", "/kit/v1/responses/resp_1?stream=true"),
    ],
)
@pytest.mark.parametrize("protocol", list(Protocol))
async def test_what_is_not_offered_says_what_to_do(
    kit: Kit, method: str, path: str, protocol: Protocol
) -> None:
    version = {"anthropic-version": "2023-06-01"} if protocol is Protocol.ANTHROPIC else {}
    answer = await kit.http.request(method, path, headers=kit.headers | version)
    error = _well_formed(answer, protocol)
    assert answer.status_code == 400
    assert error["code"] in ("not_offered", "unsupported_parameter")
    assert len(error["message"]) > 40


BAD: Final[dict[str, Any]] = {
    "not json": b"{",
    "not an object": b"[]",
    "no model": {},
    "another model": {"model": "gpt-x", "messages": [{"role": "user", "content": "Hi"}]},
    "no messages": {"model": "eulen", "messages": []},
    "a surrogate": b'{"model":"eulen","messages":[{"role":"user","content":"\\ud800"}]}',
    "a tool": {
        "model": "eulen",
        "messages": [{"role": "user", "content": "Hi"}],
        "tools": [{"type": "function", "function": {"name": "f"}}],
    },
    "last from the assistant": {
        "model": "eulen",
        "messages": [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Yes"}],
    },
    "an option nobody has": {
        "model": "eulen",
        "messages": [{"role": "user", "content": "Hi"}],
        "eulen": {"speed": 3},
    },
    "a long one on a silent connection": {
        "model": "eulen-council",
        "messages": [{"role": "user", "content": "Hi"}],
    },
    "a page to fetch": {
        "model": "eulen",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
                    {"type": "image", "source": {"type": "url", "url": "https://x.test/a.png"}},
                ],
            }
        ],
    },
    "instructions past their bound": {
        "model": "eulen",
        "system": "a" * 20_000,
        "messages": [
            {"role": "system", "content": "a" * 20_000},
            {"role": "user", "content": "Hi"},
        ],
    },
}


def _well_formed(answer: httpx2.Response, protocol: Protocol) -> dict[str, Any]:
    """The failure, checked to be in its protocol's shape and to name nothing."""
    found = answer.json()
    assert_says_nothing(answer.text.replace("gpt-x", ""))
    assert answer.headers["content-type"] == "application/json"
    assert answer.headers["x-request-id"] == answer.headers["request-id"]
    error = found["error"]
    if protocol is Protocol.ANTHROPIC:
        assert found["type"] == "error"
        assert found["request_id"] == answer.headers["request-id"]
        assert set(error) == {"type", "message", "code"}
    else:
        assert set(found) == {"error"}
        assert set(error) == {"message", "type", "param", "code"}
    assert error["message"]
    assert isinstance(error, dict)
    return error


class TestARequestThatCannotBeHonoured:
    @pytest.mark.parametrize("sent", list(BAD.values()), ids=list(BAD))
    @pytest.mark.parametrize(
        ("path", "protocol"),
        [("chat/completions", Protocol.OPENAI), ("messages", Protocol.ANTHROPIC)],
    )
    async def test_is_told_what_to_change(
        self, kit: Kit, path: str, protocol: Protocol, sent: Any
    ) -> None:
        raw = sent if isinstance(sent, bytes) else json.dumps(sent).encode()
        answer = await kit.http.post(f"/kit/v1/{path}", content=raw, headers=kit.headers)
        assert answer.status_code in (400, 404), answer.text
        _well_formed(answer, protocol)
        assert kit.model.streamed == []

    @pytest.mark.parametrize(
        ("path", "protocol"),
        [
            ("chat/completions", Protocol.OPENAI),
            ("responses", Protocol.OPENAI),
            ("messages", Protocol.ANTHROPIC),
            ("messages/count_tokens", Protocol.ANTHROPIC),
            ("files", Protocol.OPENAI),
        ],
    )
    async def test_without_a_key(self, kit: Kit, path: str, protocol: Protocol) -> None:
        for sent in ({}, {"authorization": "Bearer nonsense"}, {"x-api-key": kit.secret[:-1]}):
            answer = await kit.http.post(f"/kit/v1/{path}", content=b"{", headers=sent)
            assert answer.status_code == 401, answer.text
            error = _well_formed(answer, protocol)
            assert error["type"] == "authentication_error"

    async def test_that_no_path_or_method_takes(self, kit: Kit) -> None:
        for path in ("/kit/v1/embeddings", "/kit/v2/models", "/kit", "/kit/v1/responses/nothing"):
            answer = await kit.http.get(path, headers=kit.headers)
            assert answer.status_code == 404, path
            _well_formed(answer, Protocol.OPENAI)
        answer = await kit.http.get("/kit/v1/messages", headers=kit.headers)
        assert answer.status_code == 405
        _well_formed(answer, Protocol.ANTHROPIC)

    async def test_that_is_too_large(self, kit: Kit) -> None:
        answer = await kit.http.post(
            "/kit/v1/messages", content=b"a" * (17 * 1024 * 1024), headers=kit.headers
        )
        assert answer.status_code == 413
        assert _well_formed(answer, Protocol.ANTHROPIC)["type"] == "request_too_large"

    async def test_with_a_header_past_its_bound(self, kit: Kit) -> None:
        answer = await kit.http.post(
            "/kit/v1/responses",
            json={"model": "eulen", "input": "Hi"},
            headers=kit.headers | {"idempotency-key": "k" * 300},
        )
        assert answer.status_code == 400
        _well_formed(answer, Protocol.OPENAI)

    async def test_that_eulen_itself_breaks_on(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_body: Any) -> Any:
            raise RuntimeError("asyncpg: connection to redis refused")

        for module in (chat_completions, responses, messages):
            monkeypatch.setattr(module, "read", broken)
        transport = httpx2.ASGITransport(app=kit.app, raise_app_exceptions=False)
        async with httpx2.AsyncClient(transport=transport, base_url="http://kit") as client:
            for path, protocol in (
                ("chat/completions", Protocol.OPENAI),
                ("responses", Protocol.OPENAI),
                ("messages", Protocol.ANTHROPIC),
            ):
                answer = await client.post(f"/kit/v1/{path}", json={}, headers=kit.headers)
                assert answer.status_code == 500
                _well_formed(answer, protocol)

    async def test_everywhere_else_keeps_the_apps_own_errors(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        answer = await api.get("/v1/me")
        assert answer.status_code == 401
        assert "request_id" not in answer.json()
        assert "request-id" not in answer.headers


async def _streamed(kit: Kit, path: str, asked: dict[str, Any]) -> str:
    answer = await kit.http.post(f"/kit/v1/{path}", json=asked, headers=kit.headers)
    return answer.text


@pytest.mark.parametrize("language", list(Language))
def test_a_work_with_no_title_is_not_called_what_an_index_calls_it(language: Language) -> None:
    said = Narrator(language).research({"kind": "source", "title": "openalex:w2741809807"})
    assert said is not None
    assert_says_nothing(said)
    assert "w2741809807" not in said
    for title in ("Cells: a history", "doi:10.1000/cells", "https://x.test/a"):
        assert titled(title, language) == title


class TestInsideAStream:
    async def test_a_failure_names_nothing(self, kit: Kit) -> None:
        kit.model.breaks = True
        said = {"model": "eulen", "stream": True}
        asked = [{"role": "user", "content": "Hi"}]
        for path, sent in (
            ("chat/completions", {"messages": asked}),
            ("responses", {"input": asked}),
            ("messages", {"messages": asked, "max_tokens": 100}),
        ):
            text = await _streamed(kit, path, said | sent)
            assert "error" in text
            assert_says_nothing(text.replace("chat.completion.chunk", ""))

    async def test_nor_does_an_answer(self, kit: Kit) -> None:
        said = {"model": "eulen", "stream": True, "input": "Hi"}
        assert_says_nothing(await _streamed(kit, "responses", said))
        listed = await kit.http.get("/kit/v1/models", headers=kit.headers)
        assert_says_nothing(listed.text)
        assert all(model["owned_by"] == "eulen" for model in listed.json()["data"])
        assert [model["id"] for model in listed.json()["data"]] == list(Experience)

    async def test_nor_what_long_work_says_of_its_steps(self, kit: Kit) -> None:
        """A plan, its searches, its sources and the views: every line our own code writes."""
        await add_paper(kit)
        for model in ("eulen-deep-research", "eulen-council"):
            if model == "eulen-council":
                script_council(kit, "Two cells.")
            else:
                script_research(kit, CITED)
            text = await _streamed(
                kit, "responses", {"model": model, "stream": True, "input": "How do cells divide?"}
            )
            assert "reasoning_summary_text" in text and "response.completed" in text
            assert_says_nothing(text)

    async def test_something_nobody_foresaw_still_ends_the_stream(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def broken(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("asyncpg: connection to redis refused")

        monkeypatch.setattr("eulen.kit.runners.sources.passages", broken)
        text = await _streamed(
            kit,
            "messages",
            {
                "model": "eulen",
                "stream": True,
                "max_tokens": 100,
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )
        assert text.rstrip().splitlines()[-2] == "event: error"
        assert_says_nothing(text)


async def test_a_deployment_without_the_kit_has_no_such_path(kit: Kit, api_app: FastAPI) -> None:
    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    settings = runtime.settings.model_copy(update={"kit_enabled": False})
    setattr(api_app.state, STATE_ATTRIBUTE, replace(runtime, settings=settings))
    answer = await kit.http.get("/kit/v1/models", headers=kit.headers)
    assert answer.status_code == 404
