"""The reservation probe, proved against a simulated provider before it may spend anything.

The simulation answers with exact, known numbers, so what is checked is the probe's arithmetic,
its spending cap, its evidence, and its decision rules. Whether the real provider behaves the same
is what the probe measures.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from eulen.accounts.models import Language
from eulen.accounts.pricing.bounds import input_bound
from tools import reservation_probe as probe
from tools.reservation_probe import BudgetExceededError, Journal, Spend, peak_price

KEY = "sk-simulated-probe-key"
CORPUS = Path("eval/gold/v2/corpus.jsonl")


TOPICS = ("photosynthesis", "Roman", "prime", "lentil")


def _topic_vector(text: str) -> list[float]:
    """A vector with one axis per subject the text mentions."""
    return [float(topic in text) + 0.01 for topic in TOPICS]


class Provider:
    """Answers as a provider would, with counts the tests can state in advance."""

    def __init__(self, *, billed_in_full: bool = False) -> None:
        self.balance = Decimal("100.00")
        self.requests: list[httpx.Request] = []
        self.billed_in_full = billed_in_full
        self.rate = Decimal("0.0000012")

    def usage(self, body: dict[str, Any], output: int) -> dict[str, Any]:
        prompt = sum(len(str(message["content"])) // 4 for message in body["messages"])
        return {
            "prompt_tokens": prompt,
            "completion_tokens": output,
            "prompt_tokens_details": {"cached_tokens": 0},
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/user/balance":
            return httpx.Response(
                200,
                json={
                    "balance_infos": [
                        {"currency": "CNY", "total_balance": "999.00"},
                        {"currency": "USD", "total_balance": str(self.balance)},
                    ]
                },
            )
        if request.url.path.endswith("/embeddings"):
            text = json.loads(request.content)["input"][0]
            return httpx.Response(
                200,
                json={
                    "data": [{"embedding": _topic_vector(text)}],
                    "usage": {"prompt_tokens": 100, "cost": 0.000002},
                },
            )
        if request.url.path.endswith("/rerank"):
            documents = json.loads(request.content)["documents"]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": index, "relevance_score": 0.5} for index in range(len(documents))
                    ],
                    "usage": {"total_tokens": 9_000},
                },
            )
        body = json.loads(request.content)
        cap = int(body["max_tokens"])
        if body.get("stream"):
            return self._stream(body, cap)
        output = min(cap, 1_000)
        self.balance -= output * self.rate
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "answer"},
                        "finish_reason": "length" if output == cap else "stop",
                    }
                ],
                "usage": self.usage(body, output),
            },
        )

    def _stream(self, body: dict[str, Any], cap: int) -> httpx.Response:
        output = min(cap, 30_000)
        provider = self

        class Lines(httpx.AsyncByteStream):
            """Delivers 100 chunks, then the usage block; billed when it ends or is closed."""

            def __init__(self) -> None:
                self.delivered = 0
                self.billed = False

            def bill(self) -> None:
                if not self.billed:
                    self.billed = True
                    tokens = output if provider.billed_in_full else min(self.delivered, output)
                    provider.balance -= tokens * provider.rate

            async def __aiter__(self):  # type: ignore[no-untyped-def]
                for _ in range(100):
                    self.delivered += 1
                    chunk = {"choices": [{"delta": {"content": "x" * 10}}]}
                    yield f"data: {json.dumps(chunk)}\n\n".encode()
                usage = provider.usage(body, output)
                final = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage}
                yield f"data: {json.dumps(final)}\n\n".encode()
                self.delivered = output
                self.bill()

            async def aclose(self) -> None:
                self.bill()

        return httpx.Response(200, stream=Lines())


def client_for(provider: Provider) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(provider))


async def immediate(_: float) -> None:
    return None


def test_the_worst_case_is_the_tolerances_applied_to_the_real_rates() -> None:
    price = peak_price()

    worst = probe.worst_case_usd(price, estimated_input=1_000, max_tokens=10_000)

    expected_input = Decimal(input_bound(1_000)) * Decimal("0.30")
    expected_output = Decimal(10_701) * Decimal("1.20")
    assert worst == (expected_input + expected_output) / Decimal(1_000_000)


def test_the_cap_refuses_before_a_request_could_cross_it() -> None:
    spend = Spend(Decimal("1.00"))
    spend.hold(Decimal("0.60"))

    with pytest.raises(BudgetExceededError):
        spend.hold(Decimal("0.41"))

    assert spend.held == Decimal("0.60")


def test_settling_replaces_the_worst_case_with_the_real_cost() -> None:
    spend = Spend(Decimal("1.00"))
    spend.hold(Decimal("0.60"))
    spend.settle(Decimal("0.60"), Decimal("0.05"))

    assert spend.held == Decimal("0.05")


@pytest.mark.parametrize("cap", [Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity")])
def test_a_meaningless_cap_is_refused(cap: Decimal) -> None:
    with pytest.raises(ValueError, match="approved"):
        Spend(cap)


def test_cached_input_is_priced_from_where_the_ledger_reads_it() -> None:
    price = peak_price()
    usage = {
        "prompt_tokens": 1_000,
        "completion_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": 800},
    }

    assert probe.provider_cost(price, usage) == (
        Decimal(200) * Decimal("0.30") + Decimal(800) * Decimal("0.006")
    ) / Decimal(1_000_000)


def test_a_journal_is_written_once(tmp_path: Path) -> None:
    Journal(tmp_path).write("first")

    with pytest.raises(ValueError, match="fresh"):
        Journal(tmp_path)


async def test_only_the_registered_routes_can_be_called(tmp_path: Path) -> None:
    subject = probe.Probe(
        client_for(Provider()),
        deepseek_key=KEY,
        gateway_key=None,
        spend=Spend(Decimal(1)),
        journal=Journal(tmp_path),
    )

    with pytest.raises(ValueError, match="registered"):
        subject._url("https://example.com", "/anything")


@pytest.mark.parametrize(
    ("charged", "expected"),
    [
        (Decimal("0.01"), "billing_stops_at_disconnect"),
        (Decimal("0.50"), "billed_in_full"),
        (Decimal("0.25"), "inconclusive"),
    ],
)
def test_the_disconnect_rule_reads_the_share_of_a_full_bill(
    charged: Decimal, expected: str
) -> None:
    verdict = probe.disconnect_verdict(
        control_expected_usd=Decimal("0.20"),
        control_charged_usd=Decimal("0.20"),
        disconnected_full_usd=Decimal("0.50"),
        disconnected_charged_usd=charged,
    )

    assert verdict["verdict"] == expected


def test_the_disconnect_rule_finds_off_peak_billing_from_its_control() -> None:
    verdict = probe.disconnect_verdict(
        control_expected_usd=Decimal("0.20"),
        control_charged_usd=Decimal("0.10"),
        disconnected_full_usd=Decimal("0.50"),
        disconnected_charged_usd=Decimal("0.25"),
    )

    assert verdict["verdict"] == "billed_in_full"
    assert verdict["control_rate"] == "0.5"


def test_generations_too_short_to_resolve_settle_nothing() -> None:
    """A balance read to the cent cannot tell a share of a few cents from rounding."""
    verdict = probe.disconnect_verdict(
        control_expected_usd=Decimal("0.20"),
        control_charged_usd=Decimal("0.20"),
        disconnected_full_usd=Decimal("0.05"),
        disconnected_charged_usd=Decimal("0"),
    )

    assert verdict["verdict"] == "inconclusive"


@pytest.mark.parametrize("control", [Decimal("0.02"), Decimal("0.90")])
def test_an_instrument_that_does_not_track_known_usage_settles_nothing(control: Decimal) -> None:
    verdict = probe.disconnect_verdict(
        control_expected_usd=Decimal("0.20"),
        control_charged_usd=control,
        disconnected_full_usd=Decimal("0.50"),
        disconnected_charged_usd=Decimal("0.01"),
    )

    assert verdict["verdict"] == "inconclusive"


async def _run(
    tmp_path: Path, provider: Provider, cases: list[str], budget: str = "5"
) -> dict[str, Any]:
    async with client_for(provider) as client:
        return await probe.run(
            client,
            out=tmp_path,
            budget=Decimal(budget),
            cases=cases,
            deepseek_key=KEY,
            gateway_key=KEY,
            corpus=CORPUS,
            scenarios=[("a question", Language.EN)],
            sleep=immediate,
        )


async def test_the_contract_case_reports_each_fact_it_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "SIZES", (500, 1_000))

    report = await _run(tmp_path, Provider(), ["contract"])

    contract = report["contract"]
    assert len(contract["max_tokens"]) == 4 * 3 + 4
    assert contract["largest_output_over_cap"] == 1.0
    assert len(contract["input_estimator"]) == 3 * 2
    assert len(contract["cache_usage"]) == 3


async def test_a_run_keeps_every_response_and_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "SIZES", (500,))

    await _run(tmp_path, Provider(), ["contract", "gateway"])

    journal = (tmp_path / "journal.jsonl").read_text(encoding="utf-8")
    assert KEY not in journal
    assert "Authorization" not in journal
    assert '"event": "response"' in journal
    assert (tmp_path / "report.json").exists()


async def test_a_budget_too_small_stops_the_run_before_it_sends_anything(tmp_path: Path) -> None:
    """The first request could cost more than the cap: nothing may leave, and the run still
    says how it ended."""
    provider = Provider()

    with pytest.raises(BudgetExceededError):
        await _run(tmp_path, provider, ["council"], budget="0.001")

    assert provider.requests == []
    assert (tmp_path / "report.json").exists()


@pytest.mark.parametrize(
    ("billed_in_full", "expected"),
    [(False, "billing_stops_at_disconnect"), (True, "billed_in_full")],
)
async def test_the_disconnect_case_tells_the_two_behaviours_apart(
    tmp_path: Path, billed_in_full: bool, expected: str
) -> None:
    report = await _run(tmp_path, Provider(billed_in_full=billed_in_full), ["disconnect"])

    assert report["disconnect"]["stream"]["verdict"] == expected


async def test_the_council_case_reads_what_each_stage_wrote(tmp_path: Path) -> None:
    report = await _run(tmp_path, Provider(), ["council"])

    written: dict[str, list[int]] = report["council"]["high"]["output_tokens"]
    assert {purpose: len(counts) for purpose, counts in written.items()} == {
        "council_take": 4,
        "council_review": 4,
        "council_synthesis": 1,
    }


async def test_the_gateway_case_keeps_the_reported_charge_beside_the_catalogs(
    tmp_path: Path,
) -> None:
    report = await _run(tmp_path, Provider(), ["gateway"])

    assert [row["reported_cost_usd"] for row in report["gateway"]["embeddings"]] == [0.000002] * 3


async def test_the_council_case_measures_each_level_at_its_own_cap(tmp_path: Path) -> None:
    provider = Provider()
    async with client_for(provider) as client:
        report = await probe.run(
            client,
            out=tmp_path,
            budget=Decimal(5),
            cases=["council"],
            deepseek_key=KEY,
            gateway_key=KEY,
            corpus=CORPUS,
            scenarios=[("a question", Language.EN)],
            sleep=immediate,
            council_levels=("low", "max"),
        )

    assert set(report["council"]) == {"low", "max"}
    caps = {json.loads(request.content)["max_tokens"] for request in provider.requests}
    assert caps == {16_000, 128_000}
    sessions = [
        json.loads(line)
        for line in (tmp_path / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["level"] for row in sessions if row["event"] == "council_session"] == [
        "low",
        "max",
    ]


def test_a_council_plan_gives_each_level_its_own_scenarios() -> None:
    plan = probe.council_plan("high:3:9,low:3:5,max", Path("eval/thinking/corpus.json"))

    # Each scenario is asked in both languages.
    assert {level: len(sessions) for level, sessions in plan.items()} == {
        "high": 12,
        "low": 4,
        "max": 6,
    }


async def test_the_embedding_case_shows_a_pooled_text_still_points_at_its_parts(
    tmp_path: Path,
) -> None:
    report = await _run(tmp_path, Provider(), ["embedding"])

    embedding = report["embedding"]
    assert [piece["answered"] for piece in embedding["pieces"]] == [True, True]
    for answer in embedding["pooled"].values():
        assert answer["pooled_to_query"] > answer["pooled_to_unrelated"]


async def test_the_rerank_case_reports_timing_and_what_it_billed(tmp_path: Path) -> None:
    provider = Provider()

    report = await _run(tmp_path, provider, ["rerank"])

    assert set(report["rerank"]["latency_seconds"]) == {"en", "ar"}
    assert report["rerank"]["billed_over_estimate_largest"] > 0
    assert len(provider.requests) == 2 * probe.RERANK_CALLS


async def test_the_data_policy_case_asks_every_route_under_every_policy(tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []
    forms: list[bytes] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/transcriptions"):
            forms.append(request.content)
            if b"not-a-policy" in request.content:
                return httpx.Response(400, json={"error": {"message": "invalid"}})
            return httpx.Response(200, json={"text": "", "duration": 2})
        body = json.loads(request.content)
        sent.append(body)
        if body["provider"].get("data_collection") == "not-a-policy":
            return httpx.Response(400, json={"error": {"message": "invalid"}})
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        report = await probe.run(
            client,
            out=tmp_path,
            budget=Decimal(1),
            cases=["data_policy"],
            deepseek_key=KEY,
            gateway_key=KEY,
            corpus=CORPUS,
            scenarios=[("a question", Language.EN)],
            sleep=immediate,
        )

    assert len(sent) == len(probe.POLICY_ROUTES) * len(probe.DATA_POLICIES)
    assert len(forms) == 2 * len(probe.DATA_POLICIES)
    assert b"provider[data_collection]" in forms[0]
    for route in (*probe.POLICY_ROUTES, "transcription", "transcription_json_field"):
        outcome = report["data_policy"][route]
        assert outcome["no_retention_or_training"]["status"] == 200
        assert outcome["invalid_control"]["status"] == 400


async def test_each_paid_call_is_filed_in_the_spend_register(tmp_path: Path) -> None:
    """§18.9 Group D spend that reaches only a run's own report is not in the register."""

    class Register:
        def __init__(self) -> None:
            self.purposes: list[str] = []

        async def record(self, usage: Any, *, purpose: Any, at: Any, model: str) -> bool:
            assert usage.output_tokens > 0
            assert model == probe.CHAT_MODEL
            self.purposes.append(purpose.value)
            return True

    register = Register()
    async with client_for(Provider()) as client:
        await probe.run(
            client,
            out=tmp_path,
            budget=Decimal(5),
            cases=["council"],
            deepseek_key=KEY,
            gateway_key=None,
            corpus=CORPUS,
            scenarios=[("a question", Language.EN)],
            sleep=immediate,
            register=register,  # type: ignore[arg-type]
        )

    assert sorted(set(register.purposes)) == [
        "council_review",
        "council_synthesis",
        "council_take",
    ]
    assert len(register.purposes) == 9


def test_a_run_without_its_key_does_not_start() -> None:
    code = probe.main(
        ["run", "--out", "unused", "--budget-usd", "1", "--cases", "contract"],
    )

    assert code == 2
