"""§33.1's launch-readiness instruments, and the spend recorder all three share.

**None of these can be run against a live provider in CI** (§29.3 exercises the inference
provider against recorded fixtures), so what is asserted here is everything that does not
need one: the prompt construction, the measurement arithmetic, the refusals, and the
reports. The provider round trip is the part a founder runs by hand at launch, and
`OPERATIONS.md` §7 carries the commands.

**Every one records its spend under its own `activity`** (§32.72). That is asserted in
`tests/eulen/analytics/test_activity.py`, which holds the dimension's acceptance criteria;
what is asserted here is that each tool reaches for the right member.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config import Environment, load_settings
from eulen.accounts.events.activity import Activity
from eulen.accounts.pricing.catalog import ModelKey, ModelKind, ModelPrice, default_catalog
from tools import evidence, ledger, load_test, prefix_cache, spend

CHAT_MODEL = "deepseek-flash"
"""The catalogued chat model, which every tool's spend is priced as."""


class FakeUsage:
    """The provider's `usage` block, in the OpenAI-compatible shape the route speaks."""

    def __init__(self, prompt: int, completion: int, cached: int = 0) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.prompt_tokens_details = _Details(cached) if cached else None


class _Details:
    def __init__(self, cached: int) -> None:
        self.cached_tokens = cached


# ------------------------------------------------------------------ the recorder ---


def test_usage_is_read_from_the_providers_own_block() -> None:
    """§12's standard: "recorded token counts equal the provider's own reported usage".

    `input_tokens` is the **uncached remainder**, because `ModelPrice.cost_usd` prices
    cached input separately and adding the two would bill the cached portion twice.
    """
    measured = spend.usage_from(FakeUsage(prompt=1_332, completion=64, cached=1_024))

    assert measured.input_tokens == 308
    assert measured.cached_input_tokens == 1_024
    assert measured.output_tokens == 64


def test_a_missing_usage_block_yields_nothing_rather_than_a_guess() -> None:
    """A fabricated number is the one thing that cannot satisfy a measurement."""
    assert spend.usage_from(None).empty is True


def test_usage_accumulates_across_calls() -> None:
    total = spend.Usage(input_tokens=10, output_tokens=5) + spend.Usage(
        input_tokens=1, cached_input_tokens=2, output_tokens=3
    )

    assert (total.input_tokens, total.cached_input_tokens, total.output_tokens) == (11, 2, 8)


async def test_the_recorder_prices_from_the_catalog_the_ledger_uses() -> None:
    """A recorder with its own pricing would eventually disagree with the ledger it is
    meant to be summable against."""
    settings = load_settings(Environment.TEST).model_copy(update={"inference_model": CHAT_MODEL})
    recorder = spend.recorder(settings, httpx2.AsyncClient(), Activity.LOAD_TEST)
    usage = spend.Usage(input_tokens=10_000, cached_input_tokens=2_048, output_tokens=500)

    await recorder.record(usage)

    price = default_catalog().model_price(
        ModelKey(provider="deepseek", model=CHAT_MODEL, service_tier="standard"),
        datetime.now(UTC),
    )
    assert recorder.cost_usd == price.cost_usd(
        input_tokens=10_000, cached_input_tokens=2_048, output_tokens=500
    )


async def test_a_token_call_with_no_model_to_price_it_as_is_refused() -> None:
    recorder = spend.recorder(
        load_settings(Environment.TEST), httpx2.AsyncClient(), Activity.LOAD_TEST
    )
    with pytest.raises(ValueError, match="model"):
        await recorder.record(spend.Usage(input_tokens=1))


def test_cached_input_is_catalogued_below_uncached() -> None:
    """§33.1 item 4's pricing half, from DeepSeek's published pricing: cached input is
    billed at $0.006 against $0.30 (`eval/launch/deepseek_pricing.json`)."""
    price = default_catalog().model_price(
        ModelKey(provider="deepseek", model=CHAT_MODEL, service_tier="standard"),
        datetime.now(UTC),
    )

    assert price.cached_input_per_million is not None
    assert price.cached_input_per_million < price.input_per_million


def test_the_run_report_stands_whether_or_not_the_sink_was_reachable() -> None:
    """§32.72's obligation: an activity run before the mechanism is reachable still records
    its own spend in its run report."""
    settings = load_settings(Environment.TEST)
    recorder = spend.recorder(settings, httpx2.AsyncClient(), Activity.OCR_BAKEOFF)

    report = recorder.report()

    assert report["activity"] == "ocr_bakeoff"
    assert report["recorded_to_stream"] is False
    assert report["calls"] == 0


# ------------------------------------------------------------------- the load test ---


def test_the_prompt_is_sized_with_eulens_own_tokenizer() -> None:
    """The number on the command line is the number the provider sees.

    Prose rather than random padding, because a tokenizer compresses natural language and
    does not compress noise — a prompt padded with noise would reach the requested token
    count at a fraction of a real RAG payload's character count.
    """
    from eulen.inference.tokens import count_text

    prompt = load_test.build_prompt(4_000)
    measured = count_text(prompt)

    assert 3_500 < measured < 4_500
    assert load_test.QUESTION in prompt


def test_a_level_result_reports_percentiles_and_throughput() -> None:
    """§20.4's question is where throughput stops rising and latency starts."""
    result = load_test.LevelResult(
        concurrency=4, requests=4, failures=0, wall_seconds=2.0, latencies=[1.0, 2.0, 3.0, 4.0]
    )

    payload = result.as_json()

    assert payload["throughput_per_second"] == 2.0
    assert payload["latency_seconds"]["p50"] == 3.0
    assert payload["latency_seconds"]["max"] == 4.0


def test_a_level_with_no_completions_reports_no_latency_rather_than_zero() -> None:
    """Zero latency would claim every request was instant."""
    payload = load_test.LevelResult(
        concurrency=1, requests=1, failures=1, wall_seconds=1.0
    ).as_json()

    assert payload["latency_seconds"]["p50"] is None
    assert payload["throughput_per_second"] == 0.0


def test_the_load_test_refuses_when_no_provider_is_configured() -> None:
    """A load test with nothing to load is a broken instrument, not a passing run."""
    assert load_test.main(["--requests", "1"]) == load_test.EXIT_UNRUNNABLE


# --------------------------------------------------------------- the prefix cache ---


def test_a_prefix_below_one_cache_block_is_refused() -> None:
    """§33.1 item 4: a prefix below 1,024 tokens reports zero cached input however often it
    is replayed — "a threshold rather than an absence".

    A measurement taken under it answers nothing, so the run refuses rather than producing
    a confident zero.
    """
    assert (
        prefix_cache.main(["--prefix-tokens", str(spend.CACHE_BLOCK_TOKENS - 1)])
        == prefix_cache.EXIT_UNRUNNABLE
    )


def test_the_cached_share_is_none_where_nothing_was_measured() -> None:
    measurement = prefix_cache.Measurement(label="identical_replay", calls=0, usage=spend.Usage())

    assert measurement.cached_share is None
    assert measurement.as_json()["cached_share"] is None


def test_the_cached_share_is_the_multiplier_a_rate_would_apply_to() -> None:
    """The response reports tokens, not money — so what the run produces is the share, and
    a published rate turns it into a saving."""
    measurement = prefix_cache.Measurement(
        label="council_trailing_role",
        calls=3,
        usage=spend.Usage(input_tokens=924, cached_input_tokens=3_072, output_tokens=192),
    )

    assert measurement.cached_share == pytest.approx(3_072 / 3_996)


def _price(cached: str | None) -> ModelPrice:
    return ModelPrice(
        key=ModelKey(provider="deepseek", model="m", service_tier="standard"),
        kind=ModelKind.CHAT,
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        input_per_million=Decimal("0.06"),
        cached_input_per_million=None if cached is None else Decimal(cached),
        output_per_million=Decimal("0.18"),
        per_million_seconds=None,
        source="test",
        evidence="test",
        version="000000000000",
    )


def test_cached_input_is_costed_at_its_own_rate() -> None:
    """§33.1 item 4's pricing half. At a cached rate of $0.015 against $0.06, a million
    cached tokens is a quarter the cost of a million uncached ones."""
    measurement = prefix_cache.Measurement(
        label="council_trailing_role",
        calls=3,
        usage=spend.Usage(input_tokens=1_000_000, cached_input_tokens=1_000_000),
    )

    assert measurement.input_cost_usd(_price("0.015")) == Decimal("0.075")


def test_an_unset_cached_rate_bills_at_the_full_input_rate() -> None:
    """Absent a published rate, cached input is charged as uncached — which can overstate a
    cost and never understate one."""
    measurement = prefix_cache.Measurement(
        label="council_trailing_role",
        calls=3,
        usage=spend.Usage(input_tokens=1_000_000, cached_input_tokens=1_000_000),
    )

    assert measurement.input_cost_usd(_price(None)) == Decimal("0.12")


def test_the_council_saving_compares_the_two_layouts_in_money() -> None:
    """The item decides "the size of Council's cost saving", which a cached share alone
    cannot state: it takes the share and the rate together."""
    trailing = prefix_cache.Measurement(
        label="council_trailing_role",
        calls=3,
        usage=spend.Usage(input_tokens=400_000, cached_input_tokens=600_000),
    )
    prompted = prefix_cache.Measurement(
        label="council_system_prompt",
        calls=3,
        usage=spend.Usage(input_tokens=1_000_000, cached_input_tokens=0),
    )

    saving = prefix_cache._council_saving([trailing, prompted], _price("0.015"))

    assert saving is not None
    assert Decimal(saving["trailing_role_usd"]) == Decimal("0.033")
    assert Decimal(saving["system_prompt_usd"]) == Decimal("0.06")
    assert saving["saved_share"] == 0.45


def test_no_saving_is_claimed_without_both_layouts() -> None:
    only_one = prefix_cache.Measurement(
        label="council_trailing_role", calls=3, usage=spend.Usage(input_tokens=1)
    )

    assert prefix_cache._council_saving([only_one], _price("0.015")) is None


def test_the_panelist_roles_differ_so_the_comparison_measures_a_layout() -> None:
    """A comparison in which every panelist sent identical bytes would measure
    deduplication rather than §32.32's layout."""
    assert len(set(prefix_cache.ROLE_INSTRUCTIONS)) == len(prefix_cache.ROLE_INSTRUCTIONS)


def test_the_shared_prefix_is_built_above_the_cache_block() -> None:
    from eulen.inference.tokens import count_text

    assert count_text(prefix_cache.build_prefix(4_096)) > spend.CACHE_BLOCK_TOKENS


# ------------------------------------------------------------------ the ledger ---


def stream_over(rows: list[dict[str, Any]]) -> Any:
    """A configured cost-ledger stream whose SQL endpoint answers with `rows`.

    Substituted for `build_cost_ledger_stream` rather than patching the HTTP client
    globally: what the tool must get right is the arithmetic over what the stream returns,
    and a global patch would also intercept clients these tests do not own.
    """
    from eulen.accounts.events.tinybird import CostLedgerStream

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": rows})

    return CostLedgerStream(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_url="https://api.tinybird.example",
        token="p.test",
        datasource="eulen_cost_ledger",
    )


async def test_the_register_lists_every_activity_including_the_ones_that_never_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§18.9's register is an inventory before it is a measurement.

    An activity that has not run yet is a zero with a name rather than an absence a reader
    has to notice.
    """
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_over(
            [
                {"activity": "product", "calls": 10, "real_cost_usd": "1.25"},
                {"activity": "load_test", "calls": 4, "real_cost_usd": "0.50"},
            ]
        ),
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_OK
    assert len(payload["activities"]) == len(Activity)
    assert payload["product_cost_usd"] == "1.25"
    assert payload["development_cost_usd"] == "0.50"


async def test_the_register_reports_spend_it_cannot_name_beside_the_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row with no activity to sit on is reported, not dropped.

    Every row the ledger recorded before `activity` reached the datasource carries the empty
    name, so dropping them understated the register by a whole stretch of history while each
    surviving line still read as correct. That spend is neither the product's cost nor
    development's, which is why it is its own line beside the two totals rather than inside
    either of them.
    """
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_over(
            [
                {"activity": "product", "model_calls": 10, "real_cost_usd": "1.25"},
                {"activity": "", "model_calls": 4_000, "real_cost_usd": "3.00"},
            ]
        ),
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_OK
    assert payload["product_cost_usd"] == "1.25"
    assert payload["development_cost_usd"] == "0"
    assert payload["unclassified_cost_usd"] == "3.00"
    assert payload["unclassified"] == [
        {"activity": "", "calls": 4_000, "real_cost_usd": "3.00", "unpriced_vendor_units": 0}
    ]


async def test_an_unpriced_unit_under_an_unnameable_activity_still_unsets_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fully_priced` is a claim about the whole window, so it counts the rows with no line.

    An unpriced page is unpriced whoever wrote the row. Leaving these units out would let
    the report call its totals complete while the unclassified line printed beneath them
    said they were not.
    """
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_over(
            [
                {"activity": "product", "model_calls": 10, "real_cost_usd": "1.25"},
                {
                    "activity": "",
                    "vendor_calls": 12,
                    "unpriced_vendor_units": 12,
                    "real_cost_usd": "0",
                },
            ]
        ),
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_OK
    assert payload["unpriced_vendor_units"] == 12
    assert payload["fully_priced"] is False


async def test_the_register_reports_no_measurement_rather_than_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "There is nothing to report" is not the same fact as "nothing was spent"."""
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_UNMEASURED
    assert "error" in payload


async def test_the_register_reports_no_measurement_when_the_stream_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Configured and unreachable is the failure this report must not dress as a zero.

    A register of `$0.00` per activity with `fully_priced: true` and exit 0 is
    indistinguishable from a month with no spend, and it is the month where something is
    wrong that a founder would be reading the register about.
    """

    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503)

    from eulen.accounts.events.tinybird import CostLedgerStream

    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: CostLedgerStream(
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            api_url="https://api.tinybird.example",
            token="p.test",
            datasource="eulen_cost_ledger",
        ),
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_UNMEASURED
    assert "did not answer" in payload["error"]


async def test_the_overhead_is_the_share_of_a_turns_cost_its_answer_was_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every auxiliary and post-turn call is charged to its turn exactly, so this is a measured
    share and nothing more: what the work around the answers cost.

    The two categories stay apart in the payload — the auxiliary purposes are the
    architecture's five, and the memory embeddings are post-turn work no purpose can name — so
    `overhead` is their sum and the reader can see which part moved."""
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_over(
            [
                {
                    "turns": 10,
                    "auxiliary_calls": 30,
                    "auxiliary_cost_usd": "0.02",
                    "post_turn_calls": 10,
                    "post_turn_cost_usd": "0.02",
                    "primary_cost_usd": "0.06",
                }
            ]
        ),
    )

    status, payload = await ledger.overhead(days=30)

    assert status == ledger.EXIT_OK
    assert payload["auxiliary_cost_usd"] == "0.02"
    assert payload["post_turn_cost_usd"] == "0.02"
    assert payload["overhead_cost_usd"] == "0.04"
    assert payload["overhead_share"] == "0.4000"
    assert payload["auxiliary_calls_per_turn"] == 3.0
    assert payload["overhead_credits_per_turn"] == "4.000"
    assert set(payload["purposes_counted"]) == {
        "router",
        "memory_lifecycle",
        "compaction",
        "title",
        "skill_selection",
        "work_record",
    }


async def test_the_overhead_reports_no_measurement_where_there_is_no_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )

    status, payload = await ledger.overhead(days=30)

    assert status == ledger.EXIT_UNMEASURED
    assert "error" in payload


def test_the_ledger_cli_prints_json(capsys: pytest.CaptureFixture[str]) -> None:
    """JSON on stdout, for the reason `tools/retrieval_eval.py` records: the two readers are
    a person scanning a log and a job archiving the run."""
    status = ledger.main(["--report", "register", "--days", "1"])
    printed = json.loads(capsys.readouterr().out)

    assert status == ledger.EXIT_UNMEASURED
    assert printed["report"] == "register"


def stream_answering(route: Any) -> Any:
    """A `CostLedgerStream` whose aggregates are answered per query by `route(query)`."""
    from eulen.accounts.events.tinybird import CostLedgerStream

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": route(request.url.params["q"])})

    return CostLedgerStream(
        httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        api_url="https://api.tinybird.example",
        token="p.test",
        datasource="eulen_cost_ledger",
    )


async def test_the_register_says_which_vendor_left_spend_unpriced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vendor-billed activity whose units carried no price makes both totals understated,
    and the register says so and names whose units they were rather than reading as whole."""

    def route(query: str) -> list[dict[str, Any]]:
        if "GROUP BY activity, vendor" in query:
            return [
                {
                    "activity": "retrieval_eval_tier2",
                    "vendor": "firecrawl",
                    "vendor_unit": "request",
                    "calls": 3,
                    "units": 3,
                    "unpriced_units": 3,
                    "real_cost_usd": "0",
                }
            ]
        return [
            {
                "activity": "retrieval_eval_tier2",
                "vendor_calls": 3,
                "vendor_units": 3,
                "unpriced_vendor_units": 3,
                "real_cost_usd": "0",
            }
        ]

    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger, "build_cost_ledger_stream", lambda _settings, _http: stream_answering(route)
    )

    status, payload = await ledger.register(days=30)

    assert status == ledger.EXIT_OK
    assert payload["fully_priced"] is False
    assert payload["unpriced_vendors"] == ["firecrawl"]
    [row] = [line for line in payload["activities"] if line["activity"] == "retrieval_eval_tier2"]
    assert row["vendors"] == [
        {
            "vendor": "firecrawl",
            "unit": "request",
            "calls": 3,
            "units": 3,
            "unpriced_units": 3,
            "real_cost_usd": "0",
        }
    ]
    assert payload["product_cost_usd"] == "0"


async def test_the_depth_report_reads_the_bands_as_a_survival_curve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ten conversations, four of which reached a second turn: P(reaching depth 2) is 0.4,
    and each band's cost per turn is its own arithmetic."""
    settings = load_settings(Environment.TEST)
    monkeypatch.setattr(ledger, "load_settings", lambda _environment: settings)
    bands = [
        {
            "depth": 1,
            "turns": 10,
            "calls": 20,
            "input_tokens": 3000,
            "cached_input_tokens": 1000,
            "output_tokens": 500,
            "cost_usd": "0.05",
        },
        {
            "depth": 2,
            "turns": 4,
            "calls": 8,
            "input_tokens": 1000,
            "cached_input_tokens": 3000,
            "output_tokens": 200,
            "cost_usd": "0.04",
        },
    ]
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_answering(lambda _q: bands),
    )

    status, payload = await ledger.depth(days=7)

    assert status == ledger.EXIT_OK
    assert payload["conversations"] == 10
    assert payload["turns"] == 14
    assert payload["mean_depth"] == round(18 / 14, 3)
    assert payload["reached_depth"] == {"1": 1.0, "2": 0.4}
    first, second = payload["bands"]
    assert first["cost_per_turn_usd"] == "0.0050000"
    assert first["cached_share"] == 0.25
    assert first["input_tokens_per_turn"] == 400
    assert second["calls_per_turn"] == 2.0
    assert second["output_tokens_per_turn"] == 50
    assert payload["credit_usd"] == "0.001"
    assert first["credits_per_turn"] == "5.000"


async def test_bands_that_counted_no_turns_report_no_depth_rather_than_dividing_by_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream reads a missing count as zero. A window whose bands all carry zero turns
    has no depth to average and no depth-1 baseline to read a curve against."""
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )
    monkeypatch.setattr(
        ledger,
        "build_cost_ledger_stream",
        lambda _settings, _http: stream_answering(lambda _q: [{"depth": 3, "cost_usd": "0.01"}]),
    )

    status, payload = await ledger.depth(days=7)

    assert status == ledger.EXIT_OK
    assert payload["mean_depth"] is None
    assert payload["reached_depth"] == {}
    [band] = payload["bands"]
    assert band["calls_per_turn"] is None
    assert band["input_tokens_per_turn"] is None
    assert band["output_tokens_per_turn"] is None


@pytest.mark.parametrize("report", ["depth", "overhead"])
def test_every_ledger_report_reports_no_measurement_without_a_stream(
    report: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ledger, "load_settings", lambda _environment: load_settings(Environment.TEST)
    )

    status = ledger.main(["--report", report, "--days", "1"])

    assert status == ledger.EXIT_UNMEASURED
    assert "error" in json.loads(capsys.readouterr().out)


# ------------------------------------------- the orchestration, over a fake SDK client ---


class FakeCompletions:
    """`client.chat.completions`, answering with a fixed `usage` block.

    §29.3 exercises the inference provider against recorded fixtures rather than a live
    account, and the two instruments below are no exception: what is asserted is the
    orchestration — the concurrency, the replay order, the accumulation — not the provider.
    """

    def __init__(self, owner: FakeClient) -> None:
        self._owner = owner

    async def create(self, **kwargs: Any) -> Any:
        self._owner.calls.append(kwargs)
        if self._owner.fails:
            raise RuntimeError("provider unreachable")

        class _Completion:
            usage = FakeUsage(prompt=1_332, completion=64, cached=1_024)

        return _Completion()


class FakeChat:
    def __init__(self, owner: FakeClient) -> None:
        self.completions = FakeCompletions(owner)


class FakeClient:
    """An `AsyncOpenAI` stand-in recording every request it was given."""

    def __init__(self, *, fails: bool = False, **_kwargs: Any) -> None:
        self.fails = fails
        self.calls: list[dict[str, Any]] = []
        self.chat = FakeChat(self)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def configured(monkeypatch: pytest.MonkeyPatch, module: Any, *, fails: bool = False) -> list[Any]:
    """Point a tool at a configured provider whose SDK client is a fake."""
    import openai

    settings = load_settings(Environment.TEST).model_copy(
        update={
            "inference_base_url": "https://provider.example/v1",
            "inference_model": CHAT_MODEL,
            "inference_api_key": "sk-test",
        }
    )
    monkeypatch.setattr(module, "load_settings", lambda _environment: settings)
    built: list[Any] = []

    def make(**kwargs: Any) -> FakeClient:
        client = FakeClient(fails=fails, **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(openai, "AsyncOpenAI", make)
    return built


async def test_the_load_test_walks_every_level_and_reports_its_spend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One row per concurrency level, because §20.4's question is where the knee is and one
    level cannot show a knee."""
    clients = configured(monkeypatch, load_test)

    status, payload = await load_test.run(levels=(1, 2), prompt_tokens=2_048, requests=4)

    assert status == load_test.EXIT_OK
    assert [level["concurrency"] for level in payload["levels"]] == [1, 2]
    assert all(level["failures"] == 0 for level in payload["levels"])
    assert len(clients[0].calls) == 8
    # §18.9 Group D: recorded under its own activity, with the provider's own counts.
    assert payload["spend"]["activity"] == "load_test"
    assert payload["spend"]["calls"] == 8
    assert payload["spend"]["cached_input_tokens"] == 8 * 1_024


async def test_a_failing_provider_is_counted_rather_than_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load test measures failure as well as latency; a run that aborted on the first
    error would report nothing about the level it was probing."""
    configured(monkeypatch, load_test, fails=True)

    status, payload = await load_test.run(levels=(2,), prompt_tokens=1_024, requests=2)

    assert status == load_test.EXIT_OK
    assert payload["levels"][0]["failures"] == 2
    assert payload["spend"]["calls"] == 0


async def test_the_prefix_cache_run_measures_the_replay_and_both_council_layouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§33.1 item 4's two remaining questions, as far as the API can answer them.

    The Council comparison is §32.32's claim with a number behind it: the same panel, once
    with the role appended and once with it prepended as a distinct system prompt.
    """
    clients = configured(monkeypatch, prefix_cache)

    status, payload = await prefix_cache.run(replays=2, panelists=2, prefix_tokens=2_048)

    assert status == prefix_cache.EXIT_OK
    assert [row["layout"] for row in payload["measurements"]] == [
        "identical_replay",
        "council_trailing_role",
        "council_system_prompt",
    ]
    # The trailing-role layout sends the shared prefix as one user message and the role as
    # a second; the system-prompt layout puts a distinct system message in front of it.
    trailing = clients[0].calls[2]["messages"]
    prepended = clients[0].calls[4]["messages"]
    assert [message["role"] for message in trailing] == ["user", "user"]
    assert [message["role"] for message in prepended] == ["system", "user"]
    assert payload["spend"]["activity"] == "prefix_cache_measurement"
    # The response reports tokens, not money, so the run states which pricing it costed
    # against. §33.1 item 4 established a separate cached rate, which is catalogued.
    assert payload["cached_input_priced_separately"] is True
    assert payload["price_version"]
    assert payload["council_saving"] is not None


def test_the_prefix_cache_cli_prints_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configured(monkeypatch, prefix_cache)

    status = prefix_cache.main(["--replays", "1", "--panelists", "1"])
    printed = json.loads(capsys.readouterr().out)

    assert status == prefix_cache.EXIT_OK
    assert printed["cache_block_tokens"] == spend.CACHE_BLOCK_TOKENS


def test_the_load_test_cli_prints_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configured(monkeypatch, load_test)

    status = load_test.main(["--concurrency", "1", "--requests", "1"])
    printed = json.loads(capsys.readouterr().out)

    assert status == load_test.EXIT_OK
    assert printed["activity"] == "load_test"


# ------------------------------------------- the cold-prefill and fuse extensions ---


def test_a_unique_prompt_changes_the_front_of_the_prompt() -> None:
    """`--unique` must alter the *leading* bytes, or the prefix cache keys on the identical
    256K body and the measurement is a warm prefill rather than the cold one §8.2.1 requires."""
    from eulen.inference.tokens import count_text

    shared = load_test.build_prompt(2_048)
    first = load_test.build_prompt(2_048, nonce="run0-0000")
    second = load_test.build_prompt(2_048, nonce="run0-0001")

    assert first != second
    assert not first.startswith(shared[:32])
    assert 1_500 < count_text(first) < 2_600


def test_max_in_flight_reports_the_bound_not_the_label() -> None:
    """The original artifact labelled a level 200 while running 40 requests; the recorded
    bound makes that mislabel impossible to repeat unnoticed."""
    cell = load_test.Cell(label="x", concurrency=200, prompt_tokens=24_000, requests=40)
    result = load_test.LevelResult(concurrency=200, requests=40, failures=0, wall_seconds=1.0)

    assert cell.max_in_flight == 40
    assert result.as_json()["max_in_flight"] == 40


def test_a_failure_is_classified_rather_than_only_counted() -> None:
    """A report must say *how* a request failed. An untyped failure is `other`, and an
    HTTP status is read from whatever the SDK attached."""

    class ApiError(Exception):
        def __init__(self, status: int) -> None:
            super().__init__("api error")
            self.status_code = status

    assert load_test._classify(ApiError(429)) == "rate_limited"
    assert load_test._classify(ApiError(413)) == "context_too_large"
    assert load_test._classify(RuntimeError("boom")) == "other"
    assert load_test._classify(TimeoutError("slow")) == "timeout"


async def test_a_throttled_request_is_a_failure_and_never_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK repeats a `429` twice unless told not to, which would hide the level's knee."""
    import openai

    configured(monkeypatch, load_test)
    built: list[dict[str, Any]] = []
    make = openai.AsyncOpenAI

    def watched(**kwargs: Any) -> Any:
        built.append(kwargs)
        return make(**kwargs)

    monkeypatch.setattr(openai, "AsyncOpenAI", watched)
    await load_test.run(levels=(1,), prompt_tokens=1_024, requests=1)

    assert [client["max_retries"] for client in built] == [0]


async def test_an_over_budget_matrix_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fuse is arithmetic first: a matrix whose projection exceeds the ceiling must not
    build a client at all."""
    clients = configured(monkeypatch, load_test)
    cell = load_test.Cell(label="a", concurrency=1, prompt_tokens=262_144, requests=100)

    status, payload = await load_test.run(cells=(cell,), max_tokens=64, unique=True, fuse=0.01)

    assert status == load_test.EXIT_OVER_BUDGET
    assert Decimal(payload["projected_cost_usd"]) > Decimal("0.01")
    assert clients == []


async def test_a_run_whose_prompts_outgrow_its_projection_stops_before_the_fuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prompt is never shorter than one paragraph, so asking for one token under-projects the
    run. What is sent stays within the fuse, and the dataset still verifies."""
    clients = configured(monkeypatch, load_test)
    cell = load_test.Cell(label="a", concurrency=1, prompt_tokens=1, requests=3)
    _, refused = await load_test.run(cells=(cell,), max_tokens=32, fuse=0.0)
    fuse = Decimal(refused["projected_cost_usd"])

    status, payload = await load_test.run(
        cells=(cell,), max_tokens=32, fuse=float(fuse), evidence_dir=str(tmp_path)
    )

    assert status == load_test.EXIT_OK
    [client] = clients
    assert 0 < len(client.calls) < 3
    assert payload["levels"][0]["skipped"] == 3 - len(client.calls)
    assert Decimal(payload["projected_cost_usd"]) <= fuse
    assert load_test.verify_evidence(tmp_path)[1]["problems"] == []


async def test_the_evidence_dataset_records_every_request_and_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The whole point of the evidence requirement: the raw observations survive, hashed,
    and no credential can appear because no header is ever written."""
    configured(monkeypatch, load_test)
    cell = load_test.Cell(label="primary", concurrency=1, prompt_tokens=1_024, requests=2)

    status, _ = await load_test.run(
        cells=(cell,), max_tokens=32, unique=True, evidence_dir=str(tmp_path)
    )

    assert status == load_test.EXIT_OK
    names = {path.name for path in tmp_path.iterdir()}
    assert {
        evidence.ARCHIVED_REQUESTS,
        evidence.RESPONSES,
        evidence.OBSERVATIONS,
        evidence.MANIFEST,
        evidence.REPORT,
        evidence.CHECKSUMS,
    } <= names
    observations = [
        json.loads(line)
        for line in (tmp_path / evidence.OBSERVATIONS).read_text(encoding="utf-8").splitlines()
    ]
    assert len(observations) == 2
    assert all(row["provider_prompt_tokens"] == 1_332 for row in observations)
    assert all(row["reconciliation_divergence"] is not None for row in observations)
    manifest = json.loads((tmp_path / evidence.MANIFEST).read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {
        evidence.ARCHIVED_REQUESTS,
        evidence.RESPONSES,
        evidence.OBSERVATIONS,
        evidence.REPORT,
    }
    for path in tmp_path.iterdir():
        if path.suffix in {".json", ".jsonl"}:
            assert "sk-test" not in path.read_text(encoding="utf-8")


def test_the_archived_prompt_corpus_is_recoverable_scrubbed_and_hashed(tmp_path: Path) -> None:
    """The corpus is written in full and gzipped, not summarised, and the observation scrubber
    removes a live secret before it can be committed."""
    from eulen.observability.redaction import Redactor

    recorder = evidence.EvidenceRecorder(tmp_path, Redactor(["sk-live-secret-value"]))
    recorder.request(
        {"model": "m", "messages": [{"role": "user", "content": "hello"}]},
        payload_sha256=evidence.sha256_text("payload"),
    )
    recorder.response({"usage": {"prompt_tokens": 1}})
    recorder.observation({"error": "auth failed with sk-live-secret-value"})
    recorder.finalize(manifest={"k": "v"}, report={"ok": True})

    with gzip.open(tmp_path / evidence.ARCHIVED_REQUESTS, "rt", encoding="utf-8") as handle:
        [line] = handle.read().splitlines()
    assert json.loads(line)["model"] == "m"
    assert not (tmp_path / evidence.REQUESTS).exists()
    assert "sk-live-secret-value" not in (tmp_path / evidence.OBSERVATIONS).read_text("utf-8")
    assert evidence.ARCHIVED_REQUESTS in (tmp_path / evidence.CHECKSUMS).read_text("utf-8")


async def test_the_evidence_dataset_verifies_against_its_own_raw_observations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A reader who trusts only the raw files can reproduce every derivable reported figure."""
    configured(monkeypatch, load_test)
    cell = load_test.Cell(label="primary", concurrency=1, prompt_tokens=1_024, requests=2)
    await load_test.run(cells=(cell,), max_tokens=32, unique=True, evidence_dir=str(tmp_path))

    status, payload = load_test.verify_evidence(tmp_path)

    assert status == load_test.EXIT_OK
    assert payload["verified"] is True
    assert payload["problems"] == []


async def test_verification_catches_a_tampered_dataset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dataset that has been edited after the fact must fail both its hash and its arithmetic."""
    configured(monkeypatch, load_test)
    cell = load_test.Cell(label="primary", concurrency=1, prompt_tokens=1_024, requests=2)
    await load_test.run(cells=(cell,), max_tokens=32, unique=True, evidence_dir=str(tmp_path))

    observations = tmp_path / evidence.OBSERVATIONS
    rows = [json.loads(line) for line in observations.read_text(encoding="utf-8").splitlines()]
    rows[0]["latency_seconds"] = 999.0
    observations.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8"
    )

    status, payload = load_test.verify_evidence(tmp_path)

    assert status == load_test.EXIT_UNVERIFIED
    assert any("checksum" in problem for problem in payload["problems"])
    assert any("latency_seconds" in problem for problem in payload["problems"])
