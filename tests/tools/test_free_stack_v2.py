"""The v2 campaign's runner, end to end over recorded provider responses (C4).

Gate, both arms, pool and grading run as a tool runs them: through `main`, with the network answered
in-process (§29.3) and every path redirected into a temporary directory. What these hold the runner
to is what its docstrings promise — that the `after` arm asks what production asks (the router's
language, terms and hint, at the production depth), that providers outside the plan are asked and
marked, that a refusal is a missing cell rather than an empty one, that a sweep stops asking a
provider that keeps refusing and a later pass fills only the gaps, and that nothing secret reaches a
file.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.knowledge import routing
from eulen.knowledge.external import pacing
from tests.eulen.knowledge.external.test_core_and_semanticscholar import S2_PAPER
from tests.tools.recorded import RecordedModel, RecordedWeb, install
from tests.tools.v2 import write_lines
from tools import free_stack_data as data
from tools import free_stack_split as split
from tools import free_stack_trace as trace
from tools import free_stack_v2 as campaign
from tools import paper_retrieval_comparison as grading
from tools.free_stack_metrics import Arms

FAST = trace.Retry(
    rate_limited_attempts=2,
    transient_attempts=1,
    max_wait_seconds=0.0,
    backoff_seconds=(0.0,),
    transient_delay_seconds=0.0,
)
"""Two tries after a refusal and no waiting: enough to see a retry happen without sleeping."""

SECRETS = (
    "openalex-recorded",
    "springer-recorded",
    "pubmed-recorded",
    "core-recorded",
    "semanticscholar-recorded",
    "inference-recorded",
    "research@eulen.test",
)
"""The values `keyed` configures; none of them may appear in anything the runner writes."""


def keyed(settings: AppSettings) -> AppSettings:
    return settings.model_copy(
        update={
            "openalex_api_key": "openalex-recorded",
            "springer_nature_api_key": "springer-recorded",
            "pubmed_api_key": "pubmed-recorded",
            "core_api_key": "core-recorded",
            "semantic_scholar_api_key": "semanticscholar-recorded",
            "crossref_contact_email": "research@eulen.test",
            "inference_api_key": "inference-recorded",
            "model_gateway_api_key": "gateway-recorded",
        }
    )


@pytest.fixture
def workspace(
    tmp_path: Path, settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> AppSettings:
    """Every path in a temporary directory, configured providers, and pacing that never waits."""
    configured = keyed(settings)
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    monkeypatch.setattr(data, "SCRATCH", tmp_path / "v2" / "scratch")
    monkeypatch.setattr(campaign, "load_settings", lambda *_a, **_k: configured)
    monkeypatch.setattr(
        trace,
        "POLICIES",
        {
            name: replace(policy, rate_per_second=10_000.0, keyed_rate_per_second=None)
            for name, policy in pacing.POLICIES.items()
        },
    )
    return configured


def write_decisions(
    split: data.Split = data.Split.HELD_OUT,
    *,
    terms: tuple[str, ...] = ("photosynthesis",),
    hint: str | None = None,
    per_language: int = 3,
    detected: dict[str, str] | None = None,
) -> None:
    """The router's recorded decision for each query the run will ask about."""
    rows = campaign.load_queries(split, per_language=per_language)
    lines = []
    for row in rows:
        decision = routing.RoutingDecision(
            needs_retrieval=True,
            detected_language=(detected or {}).get(row.language, row.language),
            retrieval_terms=list(terms),
            scope_hint=hint,
        )
        lines.append(
            {
                "kind": "decision",
                "query_id": row.id,
                "language": row.language,
                "decision": decision.model_dump(mode="json"),
            }
        )
    path = data.router_path(split)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def events(split: data.Split = data.Split.HELD_OUT) -> list[dict[str, Any]]:
    return [e for e in data.load_events(data.calls_path(split)) if e["kind"] == "call"]


async def run(
    *,
    per_language: int = 1,
    arms: tuple[str, ...] = ("before", "after"),
    retry_unmeasured: bool = False,
) -> int:
    return await campaign.discover(
        data.Split.HELD_OUT,
        network="test-network",
        per_language=per_language,
        arms=arms,
        retry_unmeasured=retry_unmeasured,
        retry=FAST,
    )


def by_cell(found: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    return {(e["arm"], e["query_id"], e["provider"]): e for e in found}


# ----------------------------------------------------------------------- the plan ---


def test_the_plan_is_the_production_plan_and_the_extras_are_what_it_leaves_out() -> None:
    available = frozenset(data.PROVIDERS)

    english, english_extras = campaign.measurement_policies(
        "en", available=available, translated=False
    )
    arabic, arabic_extras = campaign.measurement_policies(
        "ar", available=available, translated=True
    )
    bare, bare_extras = campaign.measurement_policies("ar", available=available, translated=False)

    assert {p.provider for p in english} == {"openalex", "doaj", "crossref", "arxiv", "springer"}
    assert [p.provider for p in english_extras] == ["pubmed"]
    assert {p.provider for p in arabic} == {"openalex", "doaj", "crossref"}
    assert {p.provider for p in arabic_extras} == {"pubmed", "springer", "arxiv"}
    # Without the router's terms production cannot reach an English-only provider from an Arabic
    # question, so neither can the measurement: asking would measure a query production never makes.
    assert {p.provider for p in bare} == {"openalex", "doaj"}
    assert bare_extras == ()


def test_an_unavailable_provider_is_neither_planned_nor_an_extra() -> None:
    available = frozenset({"openalex", "doaj", "crossref", "arxiv"})

    english, extras = campaign.measurement_policies("en", available=available, translated=False)

    assert "springer" not in {p.provider for p in english}
    assert extras == ()


def test_a_router_decision_is_read_the_way_production_hands_it_to_retrieval(
    workspace: AppSettings,
) -> None:
    write_decisions(terms=("loop of henle",), hint="kidney", detected={"ar": "en"}, per_language=1)

    decisions = campaign.load_decisions(data.Split.HELD_OUT)
    arabic = decisions["ho-ar-001"]

    assert arabic.asked_language == "en"  # the router's detection, not the query's own language
    assert arabic.language == "ar"
    assert arabic.translated == ("loop of henle",)
    assert arabic.hint == "kidney"
    assert arabic.needs_retrieval


# --------------------------------------------------------------------- the gate ---


async def test_the_gate_records_what_each_provider_did_and_leaves_no_secret(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = RecordedWeb(refuse={"export.arxiv.org": 429})
    install(monkeypatch, web)

    assert await campaign.gate(network="test-network") == 0

    rows = [e for e in data.load_events(data.gates_path()) if e["kind"] == "gate"]
    outcome = {(r["provider"], r["language"]): r for r in rows}
    assert outcome[("arxiv", "en")]["outcome"] == "rate_limited"
    assert outcome[("arxiv", "en")]["measurable"] is False
    assert outcome[("arxiv", "en")]["status"] == 429
    assert outcome[("crossref", "en")]["measurable"] is True
    assert (
        "crossref",
        "ar",
    ) not in outcome  # only the Arabic-capable providers are asked in Arabic
    assert {("openalex", "ar"), ("doaj", "ar")} <= set(outcome)
    assert all(len(r["attempts"]) == 1 for r in rows)  # the gate never retries
    written = data.gates_path().read_text(encoding="utf-8") + data.runs_path().read_text(
        encoding="utf-8"
    )
    assert not any(secret in written for secret in SECRETS)


async def test_the_gate_reports_a_provider_with_no_credential_as_unavailable(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    unkeyed = workspace.model_copy(update={"openalex_api_key": None})
    monkeypatch.setattr(campaign, "load_settings", lambda *_a, **_k: unkeyed)
    web = RecordedWeb()
    install(monkeypatch, web)

    await campaign.gate(network="test-network")

    rows = {
        (r["provider"], r["language"]): r
        for r in data.load_events(data.gates_path())
        if r["kind"] == "gate"
    }
    assert rows[("openalex", "en")]["outcome"] == "unavailable"
    assert rows[("openalex", "en")]["measurable"] is False
    assert "api.openalex.org" not in web.hosts()


def test_the_gate_is_reachable_from_the_command_line(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, RecordedWeb())

    assert campaign.main(["gate", "--network", "test-network"]) == 0
    assert data.gates_path().exists()


# ------------------------------------------------------------------------ discover ---


async def test_both_arms_are_asked_and_every_provider_is_a_cell(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    assert await run() == 0

    cells = by_cell(events())
    for query in ("ho-en-001", "ho-ar-001"):
        assert {p for (arm, q, p) in cells if arm == "before" and q == query} == set(data.PROVIDERS)
    english = {p: e for (arm, q, p), e in cells.items() if arm == "after" and q == "ho-en-001"}
    assert {p for p, e in english.items() if not e["extra"]} == {
        "openalex",
        "doaj",
        "crossref",
        "arxiv",
        "springer",
    }
    assert {p for p, e in english.items() if e["extra"]} == {"pubmed"}
    arabic = {p: e for (arm, q, p), e in cells.items() if arm == "after" and q == "ho-ar-001"}
    assert {p for p, e in arabic.items() if not e["extra"]} == {"openalex", "doaj", "crossref"}
    assert {p for p, e in arabic.items() if e["extra"]} == {"pubmed", "springer", "arxiv"}
    assert {e["outcome"] for e in cells.values()} <= {"answered", "empty"}


async def test_the_after_arm_asks_what_production_asks(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router's hint is appended to the query, the router's language plans the request, and
    providers are asked at the production depth."""
    write_decisions(per_language=1, hint="kidney", terms=("nephron",), detected={"ar": "ar"})
    web = RecordedWeb()
    install(monkeypatch, web)

    await run(arms=("after",))

    arxiv = next(r for r in web.requests if r.url.host == "export.arxiv.org")
    assert "kidney" in arxiv.url.params["search_query"]
    assert arxiv.url.params["max_results"] == str(min(workspace.retrieval_candidate_limit, 50))
    assert {e["arm"] for e in events()} == {"after"}


async def test_credibility_signals_and_language_verdicts_are_recorded_per_work(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())

    await run(arms=("after",))

    openalex = by_cell(events())[("after", "ho-en-001", "openalex")]
    work = openalex["works"][0]
    assert work["signals"]["citation_count"] == 934
    assert work["signals"]["year"] == 2018
    assert work["signals"]["doi"] == "10.7717/peerj.4375"
    assert work["verified"] is True
    assert work["chars"] > 0 and work["canonical_id"].startswith("doi:")
    doaj = by_cell(events())[("after", "ho-en-001", "doaj")]["works"][0]
    assert doaj["signals"]["in_doaj"] is True


async def test_call_events_carry_timing_status_and_no_query_string_or_secret(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())

    await run()

    for event in events():
        assert event["wait_ms"] >= 0
        assert event["call_ms"] is not None and event["call_ms"] >= 0
        for attempt in event["attempts"]:
            for exchange in attempt["exchanges"]:
                assert exchange["status"] == 200
                assert "?" not in exchange["path"]
    written = "".join(
        p.read_text(encoding="utf-8")
        for p in (
            data.calls_path(data.Split.HELD_OUT),
            data.runs_path(),
            data.texts_path(data.Split.HELD_OUT),
        )
    )
    assert not any(secret in written for secret in SECRETS)
    assert "api_key" not in written


async def test_the_run_header_pins_the_code_the_inputs_and_the_machine_label(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())

    await run()

    (header,) = [e for e in data.load_events(data.runs_path()) if e["stage"] == "discover"]
    assert header["network"] == "test-network"
    assert len(header["retrieval_code_sha256"]) == 64
    assert header["inputs"]["queries"] and "@" in header["inputs"]["router"]
    assert header["settings"]["providers_configured"] == {
        "openalex": True,
        "springer": True,
        "pubmed": True,
        "core": True,
        "semanticscholar": True,
        "contact_email": True,
    }
    assert {e["run"] for e in events()} == {header["run"]}


async def test_a_run_without_router_decisions_is_refused_before_it_asks_anyone(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    web = RecordedWeb()
    install(monkeypatch, web)

    assert await run(arms=("after",)) == 2

    assert "no router decision" in capsys.readouterr().out
    assert web.requests == []


async def test_a_second_run_asks_nothing_it_already_has(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    first = RecordedWeb()
    install(monkeypatch, first)
    await run()
    recorded = len(events())

    second = RecordedWeb()
    install(monkeypatch, second)
    await run()

    assert second.requests == []
    assert len(events()) == recorded


# ------------------------------------------------------------ refusal and recovery ---


async def test_a_refusal_is_a_missing_cell_not_an_empty_one_in_both_arms(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb(refuse={"export.arxiv.org": 429}))

    await run()

    cells = by_cell(events())
    after = cells[("after", "ho-en-001", "arxiv")]
    before = cells[("before", "ho-en-001", "arxiv")]
    assert after["outcome"] == before["outcome"] == "rate_limited"
    assert after["works"] == before["works"] == []
    assert len(after["attempts"]) == FAST.rate_limited_attempts
    assert after["attempts"][0]["status"] == 429
    assert before["attempts"][0]["status"] == 429
    # The providers beside it were not disturbed.
    assert cells[("after", "ho-en-001", "crossref")]["outcome"] == "answered"


async def test_a_provider_that_keeps_refusing_is_left_alone_rather_than_asked_again(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=3)
    web = RecordedWeb(refuse={"export.arxiv.org": 429})
    install(monkeypatch, web)

    await run(per_language=3)

    arxiv = [e for e in events() if e["provider"] == "arxiv"]
    unmeasured = [e for e in arxiv if e["outcome"] == "unmeasured"]
    assert unmeasured, "the circuit never opened"
    assert all("circuit" in (e["note"] or "") for e in unmeasured)
    assert all(e["attempts"] == [] and e["works"] == [] for e in unmeasured)
    # The sweep spent requests on the refusals it needed to see and no more.
    assert web.hosts().count("export.arxiv.org") < len(arxiv) * FAST.rate_limited_attempts


async def test_a_later_pass_re_asks_only_the_cells_that_are_missing(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=3)
    install(monkeypatch, RecordedWeb(refuse={"export.arxiv.org": 429}))
    await run(per_language=3)
    before = len(events())
    missing = {
        (e["arm"], e["query_id"])
        for e in events()
        if e["provider"] == "arxiv" and e["outcome"] in ("rate_limited", "unmeasured")
    }
    assert missing

    recovered = RecordedWeb()
    install(monkeypatch, recovered)
    await run(per_language=3, retry_unmeasured=True)

    assert set(recovered.hosts()) == {"export.arxiv.org"}
    resolved = data.load_calls(data.calls_path(data.Split.HELD_OUT))
    for arm, query_id in missing:
        cell = resolved[query_id].cells(arm)["arxiv"]
        assert cell.measured, (arm, query_id)
    # Append-only: the refusals are still in the log beside the answers that replaced them.
    assert len(events()) > before
    assert any(e["outcome"] == "rate_limited" for e in events())


async def test_a_later_pass_does_not_re_ask_a_provider_that_has_no_credential(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking again does not give a provider a key."""
    unkeyed = workspace.model_copy(update={"springer_nature_api_key": None})
    monkeypatch.setattr(campaign, "load_settings", lambda *_a, **_k: unkeyed)
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run()
    springer = [e for e in events() if e["provider"] == "springer"]
    assert {e["outcome"] for e in springer} <= {"unavailable"} | {"empty"}

    again = RecordedWeb()
    install(monkeypatch, again)
    await run(retry_unmeasured=True)

    assert "api.springernature.com" not in again.hosts()


async def test_a_server_error_is_a_failed_cell_with_its_status(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)

    def broken(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500, text="")

    install(monkeypatch, RecordedWeb(extra={"api.crossref.org": broken}))

    await run()

    crossref = by_cell(events())[("after", "ho-en-001", "crossref")]
    assert crossref["outcome"] == "failed"
    assert crossref["attempts"][0]["status"] == 500


# ---------------------------------------------------------------------- the pool ---


async def test_the_pool_holds_every_work_a_page_can_hold_and_nothing_else(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run()

    assert campaign.main(["pool", "--split", "heldout"]) == 0

    pooled = campaign.load_works(data.Split.HELD_OUT)
    calls = data.load_calls(data.calls_path(data.Split.HELD_OUT))
    assert pooled
    for query_id, record in calls.items():
        keys = {key for (q, key) in pooled if q == query_id}
        arms = Arms(record, now_year=datetime.now(UTC).year, language_gate=True)
        assert set(arms.production) <= keys
        assert set(arms.before or []) <= keys
        for provider in arms.extras:
            assert set(arms.with_(provider)) <= keys
    assert all(work.abstract for work in pooled.values())


async def test_the_pool_ranks_at_the_year_of_the_discovery_and_not_a_later_one(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report ranks at the discovery's year, so a pool ranked at the clock's, or at a later
    run's, could leave out a work the report then finds on a page, ungraded."""
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run()
    [header] = data.load_events(data.runs_path())
    discovered = header | {"now_year": 2020}
    write_lines(data.runs_path(), [discovered, header | {"stage": "grade", "now_year": 2021}])
    asked: set[int] = set()
    pool_keys = data.pool_keys

    def watched(*args: Any, **kwargs: Any) -> set[str]:
        asked.add(kwargs["now_year"])
        return pool_keys(*args, **kwargs)

    monkeypatch.setattr(data, "pool_keys", watched)

    campaign.pool(data.Split.HELD_OUT)

    assert asked == {2020}


async def test_the_pool_file_is_deterministic_bytes(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compressed with a zero timestamp, so the same evidence is the same file."""
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run()

    campaign.pool(data.Split.HELD_OUT)
    first = data.works_path(data.Split.HELD_OUT).read_bytes()
    campaign.pool(data.Split.HELD_OUT)

    assert data.works_path(data.Split.HELD_OUT).read_bytes() == first
    with gzip.open(data.works_path(data.Split.HELD_OUT), "rt", encoding="utf-8") as handle:
        assert json.loads(handle.readline())["query_id"]


# --------------------------------------------------------------------- grading ---


def grades_for(body: dict[str, Any]) -> str:
    prompt = body["messages"][0]["content"]
    shown = sorted({int(index) for index in re.findall(r"^\[(\d+)\]", prompt, re.M)})
    return json.dumps({"grades": [{"i": i, "g": 3 if i == 0 else 1} for i in shown]})


async def prepared_for_grading(monkeypatch: pytest.MonkeyPatch, model: RecordedModel) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb(), model)
    await run()
    campaign.pool(data.Split.HELD_OUT)


async def test_every_pooled_pair_is_graded_once_and_a_resume_asks_nothing(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordedModel(answer=grades_for)
    await prepared_for_grading(monkeypatch, model)

    assert await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=2) == 0

    pooled = set(campaign.load_works(data.Split.HELD_OUT))
    graded = data.load_grades(data.grades_path(data.Split.HELD_OUT))
    assert set(graded) == pooled
    assert set(graded.values()) <= {1, 3}
    lines = data.grades_path(data.Split.HELD_OUT).read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(pooled)
    row = json.loads(lines[0])
    assert row["model"] == workspace.inference_model and row["run"]

    asked = len(model.requests)
    assert await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=2) == 0
    assert len(model.requests) == asked


async def test_the_grade_run_pins_the_prompt_it_graded_with(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared_for_grading(monkeypatch, RecordedModel(answer=grades_for))

    await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=1)

    (header,) = [e for e in data.load_events(data.runs_path()) if e["stage"] == "grade"]
    assert header["inputs"]["grader_prompt"] == campaign.grader_digest()
    assert len(campaign.grader_digest()) == 64


async def test_a_pair_the_grader_could_not_grade_is_regraded_not_skipped(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`-1` is missing evidence. A resumed run grades it again, and the later line replaces it."""
    monkeypatch.setattr(grading, "asyncio", _WithoutWaiting())
    model = RecordedModel(answer=grades_for, failures=3)
    await prepared_for_grading(monkeypatch, model)

    assert await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=1) == 1
    assert -1 in data.load_grades(data.grades_path(data.Split.HELD_OUT)).values()

    assert await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=1) == 0
    graded = data.load_grades(data.grades_path(data.Split.HELD_OUT))
    assert set(graded) == set(campaign.load_works(data.Split.HELD_OUT))
    assert min(graded.values()) >= 0


class _WithoutWaiting:
    """`asyncio`, as `paper_retrieval_comparison` sees it, except that it does not sleep.

    A proxy rather than a patch of `asyncio.sleep`: the event loop under test uses the real one,
    and the module needs the rest of the library (`asyncio.Lock`) untouched."""

    @staticmethod
    async def sleep(_seconds: float) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)


async def test_grading_without_an_inference_key_is_unrunnable(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        campaign,
        "load_settings",
        lambda *_a, **_k: workspace.model_copy(update={"inference_api_key": None}),
    )

    assert await campaign.grade(data.Split.HELD_OUT, network="test-network", concurrency=1) == 2


def test_the_command_line_reaches_every_stage(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    model = RecordedModel(answer=grades_for)
    install(monkeypatch, RecordedWeb(), model)

    assert campaign.main(["discover", "--split", "heldout", "--limit-queries", "1"]) == 0
    assert campaign.main(["pool", "--split", "heldout"]) == 0
    assert campaign.main(["grade", "--split", "heldout", "--concurrency", "2"]) == 0
    assert data.grades_path(data.Split.HELD_OUT).exists()


def test_the_pace_of_the_before_arm_is_the_campaigns_own_pacer() -> None:
    """One pacer per provider across both arms, so the combined request rate to a vendor that asks
    for one call every three seconds is one call every three seconds."""
    pacer = trace.Pacer({"arxiv": False})
    limiter = campaign.PacerLimiter(pacer, "arxiv")

    assert isinstance(limiter, grading.Limiter)
    assert pacer._interval["arxiv"] == pytest.approx(3.0)


def test_the_recorder_says_what_the_pre_c4_gate_would_have_done_and_what_language_the_text_is() -> (
    None
):
    """The held-out round was measured under a check that dropped an English abstract labelled
    Arabic; new recordings carry both that verdict and the language the text is written in, so
    the gate's cost stays measurable on evidence collected after it was removed."""
    from eulen.knowledge.external.language import LanguageResolver
    from eulen.knowledge.external.materialise import ExternalCandidate
    from eulen.knowledge.models import DocumentKind

    def item(doi: str, language: str, text: str) -> ExternalCandidate:
        return ExternalCandidate(
            canonical_id=f"doi:{doi}",
            title=f"Title {doi}",
            text=text,
            language=language,
            kind=DocumentKind.PAPER,
        )

    english = "We measure the effect of electronic learning on students across two years."
    arabic = "هدفت هذه الدراسة إلى قياس أثر التعليم الإلكتروني على التحصيل الدراسي لدى الطلبة."
    refs = campaign.refs_of(
        (item("a", "ar", english), item("b", "ar", arabic), item("c", "en", english)),
        LanguageResolver(arabic_ratio=0.25),
    )

    assert [(ref.verified, ref.language) for ref in refs] == [
        (False, "en"),  # the pre-C4 gate dropped it; it is an English work
        (True, "ar"),
        (True, "en"),
    ]


# --------------------------------------------------------------- the english arm ---


async def test_the_english_arm_asks_openalex_and_doaj_in_english_for_an_arabic_question(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every provider needs an English-language list for every Arabic question, whatever the plan
    asked: OpenAlex and DOAJ were asked in Arabic by the `after` arm, so this asks them again in the
    router's English terms — the arm the language-agnostic decision cannot be made without."""
    write_decisions(terms=("thylakoid membrane", "atp synthesis"), per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    assert await run(arms=("english",)) == 0

    cells = by_cell(events())
    assert {(arm, provider) for arm, query_id, provider in cells if query_id == "ho-ar-001"} == {
        ("english", "openalex"),
        ("english", "doaj"),
    }
    english = cells[("english", "ho-ar-001", "openalex")]
    assert english["policy"]["language"] == "en"
    assert english["asked_language"] == "ar"
    assert english["extra"] is False


async def test_the_english_arm_has_nothing_to_ask_for_an_english_question(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `after` arm already asked every provider in English."""
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())

    await run(arms=("english",))

    assert not [e for e in events() if e["query_id"] == "ho-en-001"]


async def test_the_english_arm_does_not_ask_an_english_index_an_arabic_question_with_no_terms(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No English representation, nothing to ask: this is the case the plan's Arabic-native fallback
    is for, and asking English indexes the raw Arabic question is what the probes measured returning
    `404`, `406` or an arbitrary slice of a whole subset."""
    write_decisions(terms=(), per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    await run(arms=("english",))

    assert events() == []
    assert web.hosts() == []


# ------------------------------------------------------- the added arms (CORE, S2) ---


async def test_an_english_question_is_asked_of_core_and_s2_as_written_and_not_in_arabic(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    assert await run(arms=("added-en", "added-ar")) == 0

    cells = by_cell(events())
    english = {(arm, p) for (arm, q, p) in cells if q == "ho-en-001"}
    assert english == {("added-en", "core"), ("added-en", "semanticscholar")}
    asked = cells[("added-en", "ho-en-001", "core")]
    assert asked["policy"]["language"] == "en"
    assert asked["asked_language"] == "en"
    assert asked["extra"] is False


async def test_an_arabic_question_is_asked_in_arabic_words_and_in_its_english_terms(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(terms=("thylakoid membrane", "atp synthesis"), per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    assert await run(arms=("added-en", "added-ar")) == 0

    cells = by_cell(events())
    arabic = {(arm, p) for (arm, q, p) in cells if q == "ho-ar-001"}
    assert arabic == {
        ("added-en", "core"),
        ("added-en", "semanticscholar"),
        ("added-ar", "core"),
        ("added-ar", "semanticscholar"),
    }
    assert cells[("added-en", "ho-ar-001", "core")]["policy"]["requires_translation"] is True
    assert cells[("added-ar", "ho-ar-001", "core")]["policy"]["requires_translation"] is False
    sent = [
        r.url.params["q"]
        for r in web.requests
        if r.url.host == "api.core.ac.uk" and "thylakoid" in r.url.params.get("q", "")
    ]
    assert sent, "the English terms reached CORE"


async def test_an_arabic_question_with_no_english_terms_is_asked_only_in_arabic(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the `english` arm: an English index is not asked the raw Arabic question."""
    write_decisions(terms=(), per_language=1)
    install(monkeypatch, RecordedWeb())

    await run(arms=("added-en", "added-ar"))

    arabic = {(arm, p) for (arm, q, p) in by_cell(events()) if q == "ho-ar-001"}
    assert arabic == {("added-ar", "core"), ("added-ar", "semanticscholar")}


async def test_a_provider_without_a_credential_is_not_asked_in_the_added_arms(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    unkeyed = workspace.model_copy(update={"semantic_scholar_api_key": None})
    monkeypatch.setattr(campaign, "load_settings", lambda *_a, **_k: unkeyed)
    write_decisions(per_language=1)
    web = RecordedWeb()
    install(monkeypatch, web)

    await run(arms=("added-en",))

    assert {p for (_arm, _q, p) in by_cell(events())} == {"core"}
    assert "api.semanticscholar.org" not in web.hosts()


async def test_the_added_arms_need_the_routers_decisions_like_the_arms_that_plan_from_them(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, RecordedWeb())

    assert await run(arms=("added-en",)) == 2


async def test_s2_is_retried_through_productions_attempts_and_then_further_for_the_list(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether production's policy would have answered is readable from the first three attempts;
    the later ones exist so the list is obtained whenever the vendor will give it."""
    refused = {"count": 0}

    def gateway(request: httpx2.Request) -> httpx2.Response:
        refused["count"] += 1
        if refused["count"] <= 4:
            return httpx2.Response(429, json={"message": "Too Many Requests"})
        return httpx2.Response(200, json={"data": [S2_PAPER]})

    monkeypatch.setattr(
        campaign,
        "SEMANTIC_SCHOLAR_RETRY",
        replace(campaign.SEMANTIC_SCHOLAR_RETRY, backoff_seconds=(0.0,), max_wait_seconds=0.0),
    )
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb(extra={"api.semanticscholar.org": gateway}))

    await campaign.discover(
        data.Split.HELD_OUT,
        network="test-network",
        per_language=1,
        arms=("added-en",),
        retry_unmeasured=False,
        retry=trace.DEFAULT_RETRY,
    )

    cell = by_cell(events())[("added-en", "ho-en-001", "semanticscholar")]
    outcomes = [attempt["outcome"] for attempt in cell["attempts"]]
    assert outcomes == ["rate_limited"] * 4 + ["answered"]
    assert cell["outcome"] == "answered"
    assert cell["works"]


def test_a_campaign_with_its_own_retry_policy_keeps_it_for_every_provider() -> None:
    default = campaign.Campaign.__new__(campaign.Campaign)
    default.retry = trace.DEFAULT_RETRY
    custom = campaign.Campaign.__new__(campaign.Campaign)
    custom.retry = FAST

    assert campaign.retry_for(default, "semanticscholar") is campaign.SEMANTIC_SCHOLAR_RETRY
    assert campaign.retry_for(default, "core") is trace.DEFAULT_RETRY
    assert campaign.retry_for(custom, "semanticscholar") is FAST


def test_the_added_arms_are_named_frozen_and_not_default() -> None:
    assert "added-en" in data.ARMS
    assert "added-ar" in data.ARMS
    assert data.DEFAULT_ARMS == ("before", "after")
    assert set(campaign.ADDED_ARM_POLICIES) == {"added-en", "added-ar"}
    for arm, language in (("added-en", "en"), ("added-ar", "ar")):
        policies = campaign.ADDED_ARM_POLICIES[arm]
        assert {policy.provider for policy in policies} == {"core", "semanticscholar"}
        assert {policy.language for policy in policies} == {language}
    assert campaign.SEMANTIC_SCHOLAR_RETRY.backoff_seconds[:2] == (1.1, 1.1)


def test_the_english_arm_is_named_and_the_default_arms_are_the_two_the_round_was_built_around() -> (
    None
):
    assert "english" in data.ARMS
    assert data.DEFAULT_ARMS == ("before", "after")
    assert {policy.provider for policy in campaign.ENGLISH_ARM_POLICIES} == {"openalex", "doaj"}
    assert all(policy.language == "en" for policy in campaign.ENGLISH_ARM_POLICIES)


# ------------------------------------------------ the close-out's pool and grades ---


def test_the_pool_stages_are_named_in_the_order_they_were_added() -> None:
    assert data.POOL_STAGES == (
        "",
        "-lattice",
        "-lattice-english",
        "-lattice-english-rest",
        "-reranked",
        "-added",
        "-added-reranked",
        "-deep",
        "-enriched",
    )
    stage = data.works_path(data.Split.HELD_OUT, "-lattice")
    assert stage.name == "works-heldout-lattice.jsonl.gz"
    with pytest.raises(ValueError):
        data.works_path(data.Split.HELD_OUT, "-made-up")


def test_each_later_work_is_read_only_by_the_analyses_that_ask_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every earlier output is computed from the pool it was published with: the CORE / Semantic
    Scholar close-out's files and the enrichment work's join a read only when it asks for them."""
    monkeypatch.setattr(data, "ROOT", tmp_path)
    split_ = data.Split.CONFIRM
    for path in (
        data.grades_path(split_),
        data.close_out_grades_path(split_),
        data.added_grades_path(split_),
        data.enriched_grades_path(split_),
        data.lattice_ranked_path(split_),
        data.added_ranked_path(split_),
        data.enriched_ranked_path(split_),
        data.works_path(split_),
        data.works_path(split_, "-added"),
        data.works_path(split_, "-enriched"),
    ):
        path.write_bytes(b"")

    assert data.grades_paths(split_) == (
        data.grades_path(split_),
        data.close_out_grades_path(split_),
    )
    assert data.grades_paths(split_, added=True)[-1] == data.added_grades_path(split_)
    assert data.grades_paths(split_, enriched=True)[-2:] == (
        data.added_grades_path(split_),
        data.enriched_grades_path(split_),
    )
    assert data.lattice_ranked_paths(split_) == (data.lattice_ranked_path(split_),)
    assert data.lattice_ranked_paths(split_, added=True)[-1] == data.added_ranked_path(split_)
    assert data.lattice_ranked_paths(split_, enriched=True)[-1] == data.enriched_ranked_path(split_)
    assert data.works_path(split_, "-enriched") not in data.works_paths(split_)
    assert data.works_path(split_, "-enriched") in data.works_paths(split_, enriched=True)


def scratch(*works: tuple[str, str, int]) -> None:
    lines = [
        {
            "query_id": query_id,
            "key": key,
            "title": key,
            "abstract": "x" * chars,
            "url": "",
            "doi": "",
            "language": "en",
            "chars": chars,
        }
        for query_id, key, chars in works
    ]
    write_lines(data.texts_path(data.Split.HELD_OUT), lines)


def test_a_pool_stage_holds_only_what_the_earlier_stages_do_not_and_never_rewrites_them(
    workspace: AppSettings,
) -> None:
    scratch(("q1", "a", 50), ("q1", "b", 60), ("q1", "c", 70))
    first, _ = campaign.write_pool(data.Split.HELD_OUT, "", {"q1": {"a"}})
    earlier = data.works_path(data.Split.HELD_OUT).read_bytes()

    written, without_text = campaign.write_pool(
        data.Split.HELD_OUT, "-lattice", {"q1": {"a", "b", "c", "missing"}}
    )

    assert (first, written, without_text) == (1, 2, 1)
    assert data.works_path(data.Split.HELD_OUT).read_bytes() == earlier
    assert set(campaign.load_works(data.Split.HELD_OUT)) == {("q1", "a"), ("q1", "b"), ("q1", "c")}
    assert [p.name for p in data.works_paths(data.Split.HELD_OUT)] == [
        "works-heldout.jsonl.gz",
        "works-heldout-lattice.jsonl.gz",
    ]


def test_the_best_populated_copy_of_a_work_is_the_one_pooled(workspace: AppSettings) -> None:
    scratch(("q1", "a", 10), ("q1", "a", 500))

    assert campaign.scratch_texts(data.Split.HELD_OUT)[("q1", "a")]["chars"] == 500


async def test_the_close_out_grades_its_own_file_and_leaves_the_rounds_alone(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordedModel(answer=grades_for)
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb(), model)
    await run(arms=("before", "after", "english"))
    campaign.pool(data.Split.HELD_OUT)
    data.grades_path(data.Split.HELD_OUT).write_text("", encoding="utf-8")

    assert (
        await campaign.grade(
            data.Split.HELD_OUT,
            network="test-network",
            concurrency=2,
            languages=frozenset({"en"}),
        )
        == 0
    )

    assert data.grades_path(data.Split.HELD_OUT).read_text(encoding="utf-8") == ""
    written = data.load_events(data.added_grades_path(data.Split.HELD_OUT))
    assert {e["query_id"] for e in written} == {"ho-en-001"}
    assert not data.close_out_grades_path(data.Split.HELD_OUT).exists()
    merged = data.load_all_grades(data.Split.HELD_OUT, added=True)
    assert merged and all(pair[0] == "ho-en-001" for pair in merged)


async def test_only_the_pairs_a_score_reads_are_needed(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run(arms=("before", "after", "english"))
    campaign.pool(data.Split.HELD_OUT)
    pooled = set(campaign.load_works(data.Split.HELD_OUT))

    needed = campaign.needed_pairs(data.Split.HELD_OUT, frozenset({"en"}))
    whole = campaign.needed_pairs(data.Split.HELD_OUT, frozenset({"en"}), whole_pool=True)

    assert needed and all(pair[0] == "ho-en-001" for pair in needed)
    assert needed <= whole
    assert {pair for pair in pooled if pair[0] == "ho-en-001"} <= whole


def test_a_query_a_few_pairs_short_of_complete_is_finished_not_dropped(
    workspace: AppSettings,
) -> None:
    from tests.tools.v2 import event

    queries = ("ho-en-001", "ho-en-002", "ho-en-003")
    write_lines(
        data.grades_path(data.Split.HELD_OUT),
        [
            {"query_id": "ho-en-001", "key": "a", "grade": 2},
            {"query_id": "ho-en-002", "key": "a", "grade": -1},
            *[{"query_id": "ho-en-003", "key": f"k{i}", "grade": -1} for i in range(40)],
        ],
    )
    write_lines(
        data.calls_path(data.Split.HELD_OUT),
        [event(q, "openalex", keys=["a"], language="en") for q in queries],
    )

    complete = campaign.query_scope(data.Split.HELD_OUT, frozenset({"en"}), "complete")
    rest = campaign.query_scope(data.Split.HELD_OUT, frozenset({"en"}), "rest")

    assert complete == {"ho-en-001", "ho-en-002"}
    assert rest == {"ho-en-003"}
    assert campaign.query_scope(data.Split.HELD_OUT, frozenset({"en"}), "all") == complete | rest
    assert campaign.query_scope(data.Split.HELD_OUT, frozenset({"ar"}), "all") == set()


async def test_a_redone_provider_is_asked_again_though_it_was_measured_and_the_later_cell_wins(
    workspace: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An integration corrected after its cells were recorded: the old events stay in the file, the
    new ones are appended, and the record read back holds the later answer."""
    write_decisions(per_language=1)
    install(monkeypatch, RecordedWeb())
    await run(arms=("added-en",))
    first = by_cell(events())[("added-en", "ho-en-001", "core")]

    await campaign.discover(
        data.Split.HELD_OUT,
        network="test-network",
        per_language=1,
        arms=("added-en",),
        retry_unmeasured=False,
        retry=FAST,
        redo=frozenset({"core"}),
    )

    found = events()
    assert sum(1 for e in found if e["provider"] == "core" and e["arm"] == "added-en") == 4
    assert (
        sum(1 for e in found if e["provider"] == "semanticscholar" and e["arm"] == "added-en") == 2
    )
    assert first["run"] != by_cell(found)[("added-en", "ho-en-001", "core")]["run"]
    header = [
        e
        for e in data.load_events(data.runs_path())
        if e.get("stage") == "discover" and e["inputs"].get("redo")
    ]
    assert header[-1]["inputs"]["redo"] == "core"


def test_nothing_is_redone_unless_asked_and_a_redo_of_an_unasked_cell_asks_nothing() -> None:
    from tests.tools.v2 import cell, record

    row = split.Query("q1", "en", "law", "text", "concept")
    calls = {"q1": record("q1", language="en", after={"core": cell("core", ["a"])})}

    assert campaign.pending(calls, row, "after", retry_unmeasured=False) == frozenset()
    assert campaign.pending(
        calls, row, "after", retry_unmeasured=False, redo=frozenset({"core"})
    ) == frozenset({"core"})
    assert (
        campaign.pending(calls, row, "after", retry_unmeasured=False, redo=frozenset({"arxiv"}))
        == frozenset()
    )


class TestGradesDestination:
    """Where a grade lands: the analysis that reads a pair is the one that must see the line."""

    def test_the_rounds_pairs_go_to_the_rounds_file(self) -> None:
        assert campaign.grades_destination(
            data.Split.HELD_OUT, languages=None, enriched=False
        ) == data.grades_path(data.Split.HELD_OUT)

    def test_a_language_scoped_run_writes_the_close_outs_file(self) -> None:
        assert campaign.grades_destination(
            data.Split.HELD_OUT, languages=frozenset({"ar"}), enriched=False
        ) == data.added_grades_path(data.Split.HELD_OUT)

    def test_an_explicit_destination_wins_over_the_default(self) -> None:
        """The reconciliation case: a pair pooled by a changed rule belongs to the family whose
        pool grew, which is neither the round's file nor the language-scoped default."""
        assert campaign.grades_destination(
            data.Split.HELD_OUT, languages=None, enriched=False, into="close-out"
        ) == data.close_out_grades_path(data.Split.HELD_OUT)

    def test_the_enrichment_work_keeps_its_own_file(self) -> None:
        assert campaign.grades_destination(
            data.Split.CONFIRM, languages=None, enriched=True, into="added"
        ) == data.enriched_grades_path(data.Split.CONFIRM)
