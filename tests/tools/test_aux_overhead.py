"""§33.1 item 2's `w_aux` measurement — the parts that would be silently wrong if they drifted.

**The paid run is not exercised here**: it drives real turns against the inference provider,
and `OPERATIONS.md` carries the command. What is asserted is everything the number rests on
once the turns have happened — that the collector receives exactly what production's
`CostLedgerStream` sends, that the aggregation is `auxiliary_share`'s SQL, that the
coefficient is `tools/ledger.py`'s arithmetic, and that each turn hands its post-turn jobs
the worker's own context — because a drift in any of them would still print a plausible
coefficient.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.ledger import AUXILIARY_PURPOSES, baseline_cost
from eulen.accounts.models import User
from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
from eulen.analytics.tinybird import (
    EVENTS_PATH,
    CostEvent,
    CostLedgerStream,
    TokenMeasure,
)
from eulen.chat import jobs as chat_jobs
from eulen.chat.models import Thread
from eulen.chat.streaming import Event, EventKind
from eulen.data.engine import Database
from eulen.knowledge.evaluation.gold import GoldPair
from tools import aux_overhead as ao
from tools.spend import rates_from

DATASOURCE = "eulen_cost_ledger"


def _row(
    purpose: str, reservation: str | None, cost: str, user: str | None = "u1"
) -> dict[str, Any]:
    return {
        "purpose": purpose,
        "user_id": user,
        "reservation_id": reservation,
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "output_tokens": 10,
        "real_cost_usd": cost,
    }


def _pair(identifier: str, language: str) -> GoldPair:
    return GoldPair(
        id=identifier,
        query="q",
        language=language,
        relevant_chunk_ids=("c1",),
        supporting_quote="s",
    )


class TestCollector:
    async def test_it_receives_exactly_what_production_sends(self) -> None:
        """The whole claim that the sink is local and nothing else is: production's own
        `CostLedgerStream.record`, unmodified, lands its row intact in the collector."""
        event = CostEvent(
            occurred_at=datetime(2026, 9, 11, tzinfo=UTC),
            purpose="router",
            measure=TokenMeasure(
                input_tokens=412,
                cached_input_tokens=0,
                output_tokens=9,
            ),
            real_cost_usd=Decimal("0.0000263400"),
            user_id="u1",
            reservation_id="r1",
            action="message",
        )
        with ao.Collector() as collector:
            async with httpx2.AsyncClient() as http:
                stream = CostLedgerStream(
                    http, api_url=collector.url, token=ao.COLLECTOR_TOKEN, datasource=DATASOURCE
                )
                sent = await stream.record(event)

        assert sent is True
        assert collector.rows == [event.as_row()]
        assert collector.refused == 0

    async def test_a_wrong_token_is_refused_and_production_sees_a_failure(self) -> None:
        """Refused rather than accepted, so a contract change fails the run loudly instead
        of letting it measure an empty stream."""
        event = CostEvent(
            occurred_at=datetime(2026, 9, 11, tzinfo=UTC),
            purpose="chat",
            measure=TokenMeasure(
                input_tokens=1,
                cached_input_tokens=0,
                output_tokens=1,
            ),
            real_cost_usd=Decimal("0.0000001"),
        )
        with ao.Collector() as collector:
            async with httpx2.AsyncClient() as http:
                stream = CostLedgerStream(
                    http, api_url=collector.url, token="not-the-token", datasource=DATASOURCE
                )
                sent = await stream.record(event)

        assert sent is False
        assert collector.rows == []
        assert collector.refused == 1

    @pytest.mark.parametrize("path", ["/v0/eventsX", "/v0/sql", "/"])
    async def test_any_other_route_is_refused(self, path: str) -> None:
        """Exact-path matching: a prefix check would have accepted `/v0/eventsX`."""
        with ao.Collector() as collector:
            async with httpx2.AsyncClient() as http:
                response = await http.post(
                    f"{collector.url}{path}",
                    content=b'{"purpose":"chat"}',
                    headers={"Authorization": f"Bearer {ao.COLLECTOR_TOKEN}"},
                )

        assert response.status_code == 404
        assert collector.rows == []
        assert collector.refused == 1

    async def test_the_events_route_accepts_its_query_string(self) -> None:
        with ao.Collector() as collector:
            async with httpx2.AsyncClient() as http:
                response = await http.post(
                    f"{collector.url}{EVENTS_PATH}",
                    params={"name": DATASOURCE},
                    content=b'{"purpose":"chat"}\n{"purpose":"title"}',
                    headers={"Authorization": f"Bearer {ao.COLLECTOR_TOKEN}"},
                )

        assert response.status_code == 202
        assert [row["purpose"] for row in collector.rows] == ["chat", "title"]


class TestShare:
    def test_the_auxiliary_set_is_the_ledgers_own(self) -> None:
        """One definition of which calls `w_aux` covers — the one `tools/ledger.py` queries
        production with — so the two measurements cannot disagree about what counts."""
        assert frozenset(purpose.value for purpose in AUXILIARY_PURPOSES) == ao.AUXILIARY

    def test_unattributed_rows_are_excluded(self) -> None:
        """`WHERE user_id IS NOT NULL AND reservation_id IS NOT NULL`: a platform-borne call
        has no turn to be an overhead of."""
        rows = [
            _row("chat", "r1", "0.001"),
            _row("router", "r1", "0.0001"),
            _row("router", None, "0.5", user=None),
            _row("title", "r9", "0.5", user=None),
            _row("title", None, "0.5"),
        ]

        measured = ao.share(rows)

        assert measured["turns"] == 1
        assert measured["auxiliary_calls"] == 1
        assert measured["auxiliary_cost_usd"] == Decimal("0.0001")
        assert measured["primary_cost_usd"] == Decimal("0.001")

    def test_every_auxiliary_purpose_counts_and_the_generation_does_not(self) -> None:
        rows = [_row("chat", "r1", "0.01")] + [
            _row(purpose, "r1", "0.001") for purpose in sorted(ao.AUXILIARY)
        ]

        measured = ao.share(rows)

        assert measured["auxiliary_calls"] == len(ao.AUXILIARY)
        assert measured["auxiliary_cost_usd"] == Decimal("0.005")
        assert measured["primary_cost_usd"] == Decimal("0.01")

    def test_turns_are_distinct_reservations_and_a_bare_turn_counts_as_zero(self) -> None:
        """`countDistinct(reservation_id)`: a turn with no auxiliary call is still a turn,
        and dropping it would bias the coefficient up."""
        rows = [
            _row("chat", "r1", "0.01"),
            _row("router", "r1", "0.002"),
            _row("title", "r1", "0.003"),
            _row("chat", "r2", "0.01"),
        ]

        measured = ao.share(rows)

        assert measured["turns"] == 2
        assert measured["auxiliary_cost_per_turn"] == [Decimal("0.005"), Decimal(0)]

    def test_costs_sum_exactly(self) -> None:
        """String costs summed as `Decimal`, the reason `as_row` serialises them as strings."""
        rows = [_row("router", f"r{i}", "0.0000001") for i in range(3)]

        assert ao.share(rows)["auxiliary_cost_usd"] == Decimal("0.0000003")

    def test_tokens_are_reported_per_purpose(self) -> None:
        rows = [_row("router", "r1", "0.0001"), _row("router", "r2", "0.0001")]

        router = ao.share(rows)["by_purpose"]["router"]

        assert router["calls"] == 2
        assert router["cost_usd"] == "0.0002"
        assert router["mean_input_tokens"] == 100
        assert router["mean_output_tokens"] == 10


class TestDraw:
    def test_languages_are_balanced(self) -> None:
        pairs = tuple(_pair(f"en-{i}", "en") for i in range(10)) + tuple(
            _pair(f"ar-{i}", "ar") for i in range(10)
        )

        chosen = ao.draw(pairs, 4)

        assert [pair.language for pair in chosen].count("en") == 2
        assert [pair.language for pair in chosen].count("ar") == 2

    def test_the_draw_spreads_over_the_set_rather_than_taking_its_head(self) -> None:
        pairs = tuple(_pair(f"en-{i}", "en") for i in range(10)) + tuple(
            _pair(f"ar-{i}", "ar") for i in range(10)
        )

        chosen = ao.draw(pairs, 4)

        assert [pair.id for pair in chosen] == ["en-0", "en-5", "ar-0", "ar-5"]

    def test_a_request_larger_than_a_pool_takes_the_pool_once(self) -> None:
        pairs = (_pair("en-0", "en"), _pair("en-1", "en"), _pair("ar-0", "ar"))

        chosen = ao.draw(pairs, 40)

        assert sorted(pair.id for pair in chosen) == ["ar-0", "en-0", "en-1"]

    def test_a_language_with_no_pairs_is_skipped(self) -> None:
        chosen = ao.draw((_pair("en-0", "en"), _pair("en-1", "en")), 4)

        assert [pair.id for pair in chosen] == ["en-0", "en-1"]


@dataclass
class _Prepared:
    user_message_id: uuid.UUID
    thread: Thread


@dataclass
class _Runner:
    """`TurnRunner`'s two calls, scripted: the router's surface and nothing more."""

    events: tuple[Event, ...]
    asked: list[str] = field(default_factory=list)

    async def prepare(self, *, user: User, thread: Thread, content: str, **_: Any) -> _Prepared:
        self.asked.append(content)
        return _Prepared(user_message_id=uuid.uuid4(), thread=thread)

    async def run(self, prepared: _Prepared, subscription: Subscription) -> AsyncIterator[Event]:
        for event in self.events:
            yield event


@dataclass
class _Runtime:
    runner: _Runner


class TestTurn:
    """One turn and its post-turn work, against real Postgres with a scripted runner."""

    @pytest.fixture
    async def student(self, database: Database) -> uuid.UUID:
        async with database.session() as session:
            user = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
            session.add(user)
            await session.flush()
            session.add(
                Subscription(user_id=user.id, tier=Tier.ESCAPE, status=SubscriptionStatus.ACTIVE)
            )
            return user.id

    @pytest.fixture
    def jobs(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any], str]]:
        called: list[tuple[str, dict[str, Any], str]] = []

        async def extract_memory(ctx: dict[str, Any], message_id: str) -> str:
            called.append(("extract_memory", ctx, message_id))
            return "ok"

        async def generate_title(ctx: dict[str, Any], thread_id: str) -> str:
            called.append(("generate_title", ctx, thread_id))
            return "ok"

        monkeypatch.setattr(chat_jobs, "extract_memory", extract_memory)
        monkeypatch.setattr(chat_jobs, "generate_title", generate_title)
        return called

    async def test_the_post_turn_jobs_get_the_workers_context(
        self, database: Database, student: uuid.UUID, jobs: list[tuple[str, dict[str, Any], str]]
    ) -> None:
        """The two auxiliary purposes a turn does not cause inline — memory and the title —
        only count if they run under the context `worker.py` gives them."""
        runtime = _Runtime(_Runner(events=(Event(kind=EventKind.DONE, data={}),)))

        failure = await ao._turn(
            runtime, database, _pair("en-0", "en"), student, asyncio.Semaphore(1)
        )

        assert failure is None
        assert runtime.runner.asked == ["q"]
        assert [name for name, _, _ in jobs] == ["extract_memory", "generate_title"]
        assert all(ctx == {chat_jobs.STATE_KEY: runtime} for _, ctx, _ in jobs)
        assert all(uuid.UUID(identifier) for _, _, identifier in jobs)

    async def test_a_failed_turn_is_reported_and_its_jobs_are_not_run(
        self, database: Database, student: uuid.UUID, jobs: list[tuple[str, dict[str, Any], str]]
    ) -> None:
        runtime = _Runtime(
            _Runner(events=(Event(kind=EventKind.ERROR, data={"code": "provider_unavailable"}),))
        )

        failure = await ao._turn(
            runtime, database, _pair("ar-3", "ar"), student, asyncio.Semaphore(1)
        )

        assert failure == "ar-3: provider_unavailable"
        assert jobs == []

    async def test_a_missing_account_is_a_failure_not_a_crash(
        self, database: Database, jobs: list[tuple[str, dict[str, Any], str]]
    ) -> None:
        runtime = _Runtime(_Runner(events=()))

        failure = await ao._turn(
            runtime, database, _pair("en-1", "en"), uuid.uuid4(), asyncio.Semaphore(1)
        )

        assert failure == "en-1: the evaluation account is missing"
        assert runtime.runner.asked == []


class TestRefusals:
    @pytest.mark.parametrize(
        ("update", "message"),
        [
            ({"inference_base_url": None}, "inference provider"),
            ({"database_url": None}, "DATABASE_URL"),
        ],
    )
    async def test_an_unconfigured_run_refuses_before_spending(
        self,
        settings: AppSettings,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        update: dict[str, Any],
        message: str,
    ) -> None:
        configured = settings.model_copy(
            update={
                "inference_base_url": "https://inference.example",
                "inference_model": "m",
                "database_url": "postgresql://u@h/d",
                **update,
            }
        )
        monkeypatch.setattr(ao, "load_settings", lambda environment: configured)

        status, payload = await ao.run(tmp_path, turns=2)

        assert status == ao.EXIT_UNRUNNABLE
        assert message in payload["error"]


def test_the_cli_without_out_only_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run(directory: Path, *, turns: int) -> tuple[int, dict[str, Any]]:
        return ao.EXIT_OK, {"turns": turns}

    monkeypatch.setattr(ao, "run", run)
    monkeypatch.chdir(tmp_path)

    status = ao.main([])

    assert status == ao.EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"turns": 40}
    assert list(tmp_path.iterdir()) == []


def test_the_cli_writes_what_it_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[int] = []

    async def run(directory: Path, *, turns: int) -> tuple[int, dict[str, Any]]:
        asked.append(turns)
        return ao.EXIT_INCOMPLETE, {"measured_w_aux": "1.0"}

    monkeypatch.setattr(ao, "run", run)
    out = tmp_path / "nested" / "aux_overhead.json"

    status = ao.main(["--turns", "6", "--out", str(out)])

    assert status == ao.EXIT_INCOMPLETE
    assert asked == [6]
    assert json.loads(out.read_text(encoding="utf-8")) == {"measured_w_aux": "1.0"}
    assert json.loads(capsys.readouterr().out) == {"measured_w_aux": "1.0"}


class TestReport:
    PAIRS = (_pair("en-0", "en"), _pair("ar-0", "ar"))

    def test_the_coefficient_is_the_ledgers_arithmetic(self, settings: AppSettings) -> None:
        """Auxiliary cost per turn over the cost of one credit — `tools/ledger.py`'s
        expression, so this and the production report measure the same quantity."""
        rows = [
            _row("chat", "r1", "0.001"),
            _row("router", "r1", "0.0003"),
            _row("chat", "r2", "0.001"),
            _row("title", "r2", "0.0001"),
        ]
        baseline = baseline_cost(rates_from(settings))
        expected = Decimal("0.0004") / Decimal(2) / baseline

        status, payload = ao._report(settings, self.PAIRS, rows, 0, [])

        assert status == ao.EXIT_OK
        assert payload["measured_w_aux"] == str(expected.quantize(Decimal("0.0001")))
        configured = Decimal(str(settings.credit_weight_auxiliary))
        assert payload["divergence"] == str((expected - configured).quantize(Decimal("0.0001")))
        assert payload["one_credit_usd"] == str(baseline)

    def test_the_breakdown_sums_to_the_coefficient_and_leaves_the_turn_out(
        self, settings: AppSettings
    ) -> None:
        """What makes the traffic caveat checkable: each auxiliary purpose's share, adding up
        to `measured_w_aux`, with the turn's own generation in none of them."""
        rows = [
            _row("chat", "r1", "0.001"),
            _row("router", "r1", "0.0003"),
            _row("title", "r1", "0.0002"),
            _row("chat", "r2", "0.001"),
            _row("memory_lifecycle", "r2", "0.0001"),
        ]

        _, payload = ao._report(settings, self.PAIRS, rows, 0, [])

        breakdown = payload["w_aux_by_purpose"]
        assert set(breakdown) == {"router", "title", "memory_lifecycle"}
        total = sum(Decimal(value) for value in breakdown.values())
        assert abs(total - Decimal(payload["measured_w_aux"])) <= Decimal("0.0003")

    def test_nothing_measured_is_not_reported_as_a_zero(self, settings: AppSettings) -> None:
        status, payload = ao._report(settings, self.PAIRS, [], 3, ["en-0: boom"])

        assert status == ao.EXIT_UNRUNNABLE
        assert "measured_w_aux" not in payload
        assert payload["refused"] == 3

    def test_failed_turns_mark_the_run_incomplete(self, settings: AppSettings) -> None:
        rows = [_row("chat", "r1", "0.001"), _row("router", "r1", "0.0001")]

        status, payload = ao._report(settings, self.PAIRS, rows, 0, ["ar-0: rate_limited"])

        assert status == ao.EXIT_INCOMPLETE
        assert payload["failures"] == ["ar-0: rate_limited"]

    def test_free_prices_refuse_rather_than_divide_by_zero(self, settings: AppSettings) -> None:
        free = settings.model_copy(
            update={
                "inference_input_price_per_million": 0.0,
                "inference_output_price_per_million": 0.0,
                "inference_cached_input_price_per_million": 0.0,
            }
        )
        rows = [_row("chat", "r1", "0.001"), _row("router", "r1", "0.0001")]

        status, payload = ao._report(free, self.PAIRS, rows, 0, [])

        assert status == ao.EXIT_UNRUNNABLE
        assert payload["auxiliary_cost_usd"] == "0.0001"

    def test_a_single_turn_is_its_own_spread(self, settings: AppSettings) -> None:
        """`statistics.quantiles` needs two points; a single turn reports its own value."""
        rows = [_row("chat", "r1", "0.001"), _row("router", "r1", "0.0001")]

        _, payload = ao._report(settings, self.PAIRS, rows, 0, [])

        spread = payload["per_turn_w_aux"]
        assert spread["median"] == spread["p90"] == spread["max"]
        assert spread["stdev"] == 0.0


async def test_a_run_measures_the_auxiliary_work_of_real_turns(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two gold turns through the shipping path, the post-turn jobs run as the worker runs
    them, and §25.2's stream collected in process — with only the provider recorded."""
    from tests.tools.product_path import Provider, harness_settings, recorded_route

    settings = harness_settings(api_settings)
    monkeypatch.setattr(ao, "load_settings", lambda environment: settings)
    provider = Provider(needs_retrieval=False)
    recorded_route(monkeypatch, provider.respond)

    status, payload = await ao.run(ao.REPOSITORY_ROOT / "eval" / "gold" / "v1", turns=2)

    assert status == ao.EXIT_OK, payload
    assert {"chat", "router"} <= set(provider.purposes())
    assert set(provider.purposes()) & {"memory_lifecycle", "title"}
