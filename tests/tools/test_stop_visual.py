"""The visual contract check, run end to end against the registered route's wire shape.

Everything `tools.stop_visual` builds is real — the receipt hooks, the production
`VisualEmbeddingClient`, the §18.9 register recorder — and only the network answers
in-process: the gateway's OpenAI-compatible embeddings route, and the analytics sink the
register posts to. What these prove is the check's own logic: that it holds a bound before
each call, releases it only against priced usage, files every priced receipt once, and
refuses to call a page read as text a visual result.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.events.activity import Activity
from eulen.inference.client import ProviderRejectedRequestError, WireContractViolationError
from tests.eulen.inference.conftest import API_KEY
from tools import stop_visual
from tools.stop_visual import PIXEL_PROOF_TOKENS
from tools.stop_workload import VISUAL

SHA = "b" * 40
ANALYTICS = "https://analytics.stop.test"


@pytest.fixture
def route(settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppSettings:
    """The registered DeepSeek and gateway routes, with the register's sink configured."""
    configured = settings.model_copy(
        update={
            "inference_provider": "deepseek",
            "inference_service_tier": "standard",
            "inference_base_url": "https://api.deepseek.com",
            "model_gateway_provider": "openrouter",
            "model_gateway_base_url": "https://openrouter.ai/api/v1",
            "model_gateway_api_key": API_KEY,
            "analytics_api_url": ANALYTICS,
            "analytics_token": "test-token",
        }
    )
    monkeypatch.setattr(stop_visual, "load_settings", lambda environment: configured)
    # The vector archive is written relative to the working directory, as in CI.
    monkeypatch.chdir(tmp_path)
    return configured


class _Network:
    """The gateway's embeddings route and the analytics sink, in their own wire shapes."""

    def __init__(self, *, query_tokens: int = 14, document_tokens: int = 1_830) -> None:
        self.tokens = {"search_query": query_tokens, "search_document": document_tokens}
        self.vector: list[float] = [0.01] * 2048
        self.refuse: int | None = None
        self.embeddings: list[dict[str, Any]] = []
        self.register: list[dict[str, Any]] = []

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "analytics.stop.test":
            assert request.url.path == "/v0/events"
            self.register.extend(json.loads(line) for line in request.content.decode().splitlines())
            return httpx2.Response(202, json={"successful_rows": 1, "quarantined_rows": 0})
        assert str(request.url) == "https://openrouter.ai/api/v1/embeddings"
        assert request.headers["Authorization"] == f"Bearer {API_KEY}"
        body = json.loads(request.content)
        self.embeddings.append(body)
        if self.refuse is not None:
            return httpx2.Response(
                self.refuse, json={"detail": {"error": "model does not accept image input"}}
            )
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": VISUAL,
                "data": [{"object": "embedding", "index": 0, "embedding": self.vector}],
                "usage": {
                    "prompt_tokens": self.tokens[body["input_type"]],
                    "total_tokens": self.tokens[body["input_type"]],
                },
            },
        )


def _serve(monkeypatch: pytest.MonkeyPatch, network: _Network) -> None:
    """Every client the check opens answers from `network`; its hooks stay its own."""
    transport = httpx2.MockTransport(network.answer)

    class Client(httpx2.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=transport, **kwargs)

    class Module:
        AsyncClient = Client

    monkeypatch.setattr(stop_visual, "httpx2", Module)


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_both_calls_are_held_priced_registered_and_shown_to_read_pixels(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network = _Network()
    _serve(monkeypatch, network)
    path = tmp_path / "visual.jsonl"

    await stop_visual.run(path, Decimal("0.11"), [], SHA)

    query, document = network.embeddings
    assert query["input_type"] == "search_query"
    assert document["input_type"] == "search_document"
    assert document["model"] == VISUAL
    events = _events(path)
    kinds = [event["event"] for event in events]
    assert kinds[0] == "registration"
    assert kinds.count("intent") == kinds.count("priced") == kinds.count("registered") == 2
    assert all(event["reached_stream"] for event in events if event["event"] == "registered")
    complete = events[-1]
    assert complete["event"] == "complete"
    assert complete["query_tokens"] == 14
    assert complete["document_tokens"] == 1_830
    assert complete["image_uri_characters"] > 8 * PIXEL_PROOF_TOKENS
    assert complete["image_consumed"] is True
    assert complete["quality_validated"] is False
    # What is left on the cap is exactly the two priced receipts.
    priced = sum(Decimal(e["catalogued_usd"]) for e in events if e["event"] == "priced")
    assert Decimal(complete["accounted_usd"]) == priced
    assert len(network.register) == 2
    assert {row["activity"] for row in network.register} == {Activity.RETRIEVAL_EVAL_TIER2.value}
    assert {row["model"] for row in network.register} == {VISUAL}
    # The vectors are archived beside the run, never in the journal.
    assert "data" not in json.dumps([e for e in events if e["event"] == "receipt"])
    assert (tmp_path / ".stopping-workload-pool" / "visual-vectors.jsonl").exists()


async def test_a_refused_page_keeps_its_bound_and_reaches_no_register(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network = _Network()
    network.refuse = 405
    _serve(monkeypatch, network)
    path = tmp_path / "visual.jsonl"

    with pytest.raises(ProviderRejectedRequestError):
        await stop_visual.run(path, Decimal("0.11"), [], SHA)

    events = _events(path)
    [unverified] = [event for event in events if event["event"] == "unverified_call"]
    assert unverified["reason"] == "HTTP 405 without a usage receipt; the bound is retained."
    assert not [event for event in events if event["event"] in ("priced", "complete")]
    assert network.register == []


@pytest.mark.parametrize(
    ("query_tokens", "document_tokens"),
    [
        # The page's data URI read as text fills the context.
        (14, PIXEL_PROOF_TOKENS),
        # A document that cost no more than the question cannot have carried a page.
        (14, 14),
    ],
)
async def test_a_page_not_consumed_as_an_image_is_not_a_visual_result(
    route: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    query_tokens: int,
    document_tokens: int,
) -> None:
    network = _Network(query_tokens=query_tokens, document_tokens=document_tokens)
    _serve(monkeypatch, network)
    path = tmp_path / "visual.jsonl"

    with pytest.raises(ValueError, match="did not consume the page as an image"):
        await stop_visual.run(path, Decimal("0.11"), [], SHA)

    assert "complete" not in [event["event"] for event in _events(path)]


async def test_a_vector_of_another_width_cannot_enter_the_index(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network = _Network()
    network.vector = [0.01] * 1024
    _serve(monkeypatch, network)

    with pytest.raises(ValueError, match="requires 2048-d vectors"):
        await stop_visual.run(tmp_path / "visual.jsonl", Decimal("0.11"), [], SHA)


async def test_an_all_zero_vector_is_refused_by_the_production_client(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network = _Network()
    network.vector = [0.0] * 2048
    _serve(monkeypatch, network)

    with pytest.raises(WireContractViolationError, match="invalid vector"):
        await stop_visual.run(tmp_path / "visual.jsonl", Decimal("0.11"), [], SHA)


async def test_a_fixture_small_enough_to_read_as_text_is_refused_before_any_call(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network = _Network()
    _serve(monkeypatch, network)
    monkeypatch.setattr(stop_visual, "PIXEL_PROOF_TOKENS", 10**9)

    with pytest.raises(ValueError, match="too large to fit the context as text"):
        await stop_visual.run(tmp_path / "visual.jsonl", Decimal("0.11"), [], SHA)

    assert network.embeddings == []


async def test_an_unregistered_route_cannot_spend(
    route: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    elsewhere = route.model_copy(update={"inference_base_url": "https://api.example.com/v1"})
    monkeypatch.setattr(stop_visual, "load_settings", lambda environment: elsewhere)
    with pytest.raises(ValueError, match="registered DeepSeek and gateway routes"):
        await stop_visual.run(tmp_path / "visual.jsonl", Decimal("0.11"), [], SHA)


async def test_an_earlier_attempt_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "visual.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must not overwrite"):
        await stop_visual.run(path, Decimal("0.11"), [], SHA)


async def test_a_check_without_its_commit_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scoped GitHub Actions"):
        await stop_visual.run(tmp_path / "visual.jsonl", Decimal("0.11"), [], "main")


def test_the_command_line_passes_the_cap_priors_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, ...]] = []

    async def record(*args: object) -> None:
        seen.append(args)

    monkeypatch.setattr(stop_visual, "run", record)
    monkeypatch.setattr(
        "sys.argv",
        [
            "stop_visual",
            "--out",
            "v.jsonl",
            "--budget-usd",
            "0.01",
            "--prior-journal",
            "a.jsonl",
            "--prior-journal",
            "b.jsonl",
            "--sha",
            SHA,
        ],
    )
    stop_visual.main()
    assert seen == [(Path("v.jsonl"), Decimal("0.01"), [Path("a.jsonl"), Path("b.jsonl")], SHA)]
