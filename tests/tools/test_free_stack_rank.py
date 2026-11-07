"""The shipping ranking stage and reranker, over recorded candidates (C4).

The candidates come out of the campaign's own `discover` and `pool` over recorded providers, and are
ranked by the real `candidate_ranking.rank` against Postgres, with the hosted reranker's route
answering from a recording. What these hold the stage to: that it asks the route the shipping
request, that the two orders it records differ by the reranker alone, that the recorded baseline is
the order the offline replay computes, and that a route that fails leaves the baseline in place —
the degradation the hosted reranker promises, seen from the evaluation.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from eulen.knowledge.passages import Passage
from tests.tools.product_path import harness_settings
from tests.tools.recorded import RecordedWeb, install
from tests.tools.test_free_stack_v2 import FAST, keyed, write_decisions
from tests.tools.v2 import work
from tools import free_stack_data as data
from tools import free_stack_rank as rank
from tools import free_stack_trace as trace
from tools import free_stack_v2 as campaign
from tools.free_stack_metrics import Arms

TOKENS = 321


@pytest.fixture
def settings(
    api_settings: AppSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AppSettings:
    configured = keyed(harness_settings(api_settings)).model_copy(
        update={"retrieval_reranker_max_retries": 0}
    )
    monkeypatch.setattr(campaign, "load_settings", lambda *_a, **_k: configured)
    monkeypatch.setattr(rank, "load_settings", lambda *_a, **_k: configured)
    monkeypatch.setattr(data, "ROOT", tmp_path / "v2")
    monkeypatch.setattr(data, "SCRATCH", tmp_path / "v2" / "scratch")
    from dataclasses import replace

    from eulen.knowledge.external import pacing

    monkeypatch.setattr(
        trace,
        "POLICIES",
        {
            name: replace(policy, rate_per_second=10_000.0, keyed_rate_per_second=None)
            for name, policy in pacing.POLICIES.items()
        },
    )
    return configured


def route_scores(request: httpx2.Request) -> httpx2.Response:
    """The gateway's rerank route: the last document scores highest, so the order is reversed."""
    documents = json.loads(request.content)["documents"]
    return httpx2.Response(
        200,
        json={
            "results": [
                {"index": index, "relevance_score": float(index)} for index in range(len(documents))
            ],
            "usage": {"total_tokens": TOKENS},
        },
    )


def route_down(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(500, text="")


async def prepared(
    monkeypatch: pytest.MonkeyPatch, route: Callable[[httpx2.Request], httpx2.Response]
) -> None:
    write_decisions(per_language=1)
    web = RecordedWeb(extra={"openrouter.ai": route})
    install(monkeypatch, web)
    await campaign.discover(
        data.Split.HELD_OUT,
        network="test-network",
        per_language=1,
        arms=("after",),
        retry_unmeasured=False,
        retry=FAST,
    )
    campaign.pool(data.Split.HELD_OUT)


def ranked() -> dict[str, dict[str, Any]]:
    return {
        str(e["query_id"]): e
        for e in data.load_events(data.ranked_path(data.Split.HELD_OUT))
        if e["kind"] == "ranked"
    }


async def test_the_baseline_is_the_replay_and_the_reranker_alone_moves_the_order(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(monkeypatch, route_scores)

    assert (
        await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)
        == 0
    )

    records = ranked()
    assert set(records) == {"ho-en-001", "ho-ar-001"}
    calls = data.load_calls(data.calls_path(data.Split.HELD_OUT))
    year = datetime.now(UTC).year
    for query_id, record in records.items():
        # The order production's ranking stage produced is the order the offline replay computes.
        # The pool here is the round's (`pool`'s initial stage), made under the language check
        # production then had, so only works that check kept have text for the stage to rank; the
        # replay is held to the same check.
        assert (
            record["baseline"][: data.PAGE]
            == Arms(calls[query_id], now_year=year, language_gate=True).production
        )

    english = records["ho-en-001"]
    baseline, reranked = english["baseline"], english["reranked"]
    assert len(baseline) >= 2
    # Same works, reordered: the reranker changed the order and nothing else.
    assert sorted(reranked) == sorted(baseline)
    assert reranked != baseline
    assert english["candidates_without_text"] == 0
    (telemetry,) = english["rerank_calls"]
    assert telemetry["outcome"] == "reordered"
    assert telemetry["input_tokens"] == TOKENS
    assert telemetry["candidates"] == len(english["baseline_passages"])
    assert telemetry["latency_ms"] >= 0


async def test_a_route_that_fails_leaves_the_baseline_in_place(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted reranker's promise, seen from the evaluation: a failed route costs the ordering,
    never the answer, and the record says the stage degraded rather than reporting a zero gain."""
    await prepared(monkeypatch, route_down)

    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)

    english = ranked()["ho-en-001"]
    assert english["reranked"] == english["baseline"] != []
    (telemetry,) = english["rerank_calls"]
    assert telemetry["outcome"] == "degraded:error"


async def test_the_run_names_the_route_it_measured(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(monkeypatch, route_scores)

    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)

    (header,) = [e for e in data.load_events(data.runs_path()) if e["stage"] == "rank"]
    route = json.loads(header["inputs"]["reranker"])
    assert route["model"] == rank.DOCUMENTED_MODEL
    assert route["route"] == rank.DOCUMENTED_ROUTE
    assert route["from_settings"] is False
    assert header["inputs"]["calls"] and header["inputs"]["works"]


async def test_a_resumed_run_ranks_only_what_it_has_not_ranked(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(monkeypatch, route_scores)
    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)
    first = data.ranked_path(data.Split.HELD_OUT).read_text(encoding="utf-8")

    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=True)

    assert data.ranked_path(data.Split.HELD_OUT).read_text(encoding="utf-8") == first


async def test_a_resumed_run_asks_again_the_queries_whose_reranker_call_degraded(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused call stays in the record; a later attempt is the line the report reads."""
    await prepared(monkeypatch, route_down)
    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)
    assert rank.settled(data.Split.HELD_OUT) == set()
    install(monkeypatch, RecordedWeb(extra={"openrouter.ai": route_scores}))

    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=True)

    assert rank.settled(data.Split.HELD_OUT) == {"ho-en-001", "ho-ar-001"}
    lines = list(data.load_events(data.ranked_path(data.Split.HELD_OUT)))
    assert [e["query_id"] for e in lines] == ["ho-en-001", "ho-ar-001"] * 2
    assert ranked()["ho-en-001"]["rerank_calls"][0]["outcome"] == "reordered"


async def test_a_query_whose_pool_is_not_fully_graded_is_not_ranked(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ranking exists to be scored, and a query with an ungraded pair is left out of every score."""
    await prepared(monkeypatch, route_scores)
    pooled = campaign.load_works(data.Split.HELD_OUT)
    left_out = sorted({query_id for (query_id, _key) in pooled})[0]
    line = json.dumps({"query_id": left_out, "key": "unjudged", "grade": -1})
    data.grades_path(data.Split.HELD_OUT).write_text(line + "\n", encoding="utf-8")

    await rank.run(data.Split.HELD_OUT, network="test-network", per_language=1, resume=False)

    assert left_out not in ranked()
    assert ranked()


def lattice_lines() -> list[dict[str, Any]]:
    return [
        e
        for path in data.lattice_ranked_paths(data.Split.HELD_OUT, added=True)
        for e in data.load_events(path)
        if e["kind"] == "ranked"
    ]


async def test_a_lattice_configuration_is_ranked_once_per_variant_and_recorded(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The language-agnostic family goes through the real ranking stage: a configuration's recorded
    lists are fused, given their text back and reordered by the hosted route, once per variant."""
    await prepared(monkeypatch, route_scores)

    assert (
        await rank.run_lattice(
            data.Split.HELD_OUT,
            network="test-network",
            configs=["A1", "A2"],
            variants=["question", "english", "unrefined"],
            languages=frozenset({"en"}),
            resume=False,
        )
        == 0
    )

    lines = lattice_lines()
    assert {(e["config"], e["variant"], e["query_id"]) for e in lines} == {
        (config, variant, "ho-en-001")
        for config in ("A1", "A2")
        for variant in ("question", "english", "unrefined")
    }
    for line in lines:
        assert line["reranked"], line["config"]
        assert "baseline" not in line  # the un-reranked order is the replay's, not recorded here
        # A1 holds one candidate, whose one order needs no call (`rerank.ORDERED_OUTCOMES`);
        # A2 holds two, and the route reorders them.
        expected_outcome = "single" if line["config"] == "A1" else "reordered"
        assert [call["outcome"] for call in line["rerank_calls"]] == [expected_outcome]
        expected = {"openalex-en"} if line["config"] == "A1" else {"openalex-en", "crossref-en"}
        assert set(line["sources"]) == expected
        assert line["candidates_without_text"] == 0


async def test_a_family_configuration_is_ranked_by_its_own_name_and_the_deep_variant_says_its_depth(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `F:` name carries its definition, so it needs no registry; and the `deep` variant hands the
    reranker twice the shipping shortlist and records that it did."""
    await prepared(monkeypatch, route_scores)
    name = "F:crossref-en+openalex-en"

    assert (
        await rank.run_lattice(
            data.Split.HELD_OUT,
            network="test-network",
            configs=[name],
            variants=["question", "deep"],
            languages=frozenset({"en"}),
            resume=False,
        )
        == 0
    )

    lines = {line["variant"]: line for line in lattice_lines()}
    assert set(lines) == {"question", "deep"}
    assert rank.destination(data.Split.HELD_OUT, name) == data.added_ranked_path(
        data.Split.HELD_OUT
    )
    assert not data.lattice_ranked_path(data.Split.HELD_OUT).exists()
    assert lines["question"]["shortlist"] == 40
    assert lines["deep"]["shortlist"] == rank.DEEP_CANDIDATES == 80
    assert set(lines["deep"]["sources"]) == {"openalex-en", "crossref-en"}


async def test_a_lattice_run_resumed_asks_only_what_was_refused(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(monkeypatch, route_down)
    # A2, whose two candidates are sent to the route: A1's one candidate is never sent, so the
    # route being down could not refuse it.
    options = {
        "network": "test-network",
        "configs": ["A2"],
        "variants": ["question"],
        "languages": frozenset({"en"}),
    }
    await rank.run_lattice(data.Split.HELD_OUT, resume=False, **options)  # type: ignore[arg-type]
    assert rank.lattice_settled(data.Split.HELD_OUT) == set()
    install(monkeypatch, RecordedWeb(extra={"openrouter.ai": route_scores}))

    await rank.run_lattice(data.Split.HELD_OUT, resume=True, **options)  # type: ignore[arg-type]
    await rank.run_lattice(data.Split.HELD_OUT, resume=True, **options)  # type: ignore[arg-type]

    assert rank.lattice_settled(data.Split.HELD_OUT) == {("A2", "question", "ho-en-001")}
    assert len(lattice_lines()) == 2  # the refused attempt is kept, the retry added, none repeated


async def test_a_configuration_that_does_not_exist_is_unrunnable(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepared(monkeypatch, route_scores)

    assert (
        await rank.run_lattice(
            data.Split.HELD_OUT,
            network="t",
            configs=["Z9"],
            variants=["question"],
            languages=frozenset({"en"}),
            resume=False,
        )
        == 2
    )
    assert lattice_lines() == []


def test_the_english_variant_asks_the_reranker_with_the_english_representation() -> None:
    terms = ("thylakoid membrane", "thylakoid membrane", "atp synthesis")

    assert (
        rank.query_for("question", "كيف تعمل أغشية الثايلاكويد", terms)
        == "كيف تعمل أغشية الثايلاكويد"
    )
    assert rank.query_for("english", "كيف تعمل أغشية الثايلاكويد", terms) == (
        "thylakoid membrane atp synthesis"
    )
    # No English representation: the question is all there is, and it is asked as written.
    assert rank.query_for("english", "how do thylakoids work", ()) == "how do thylakoids work"
    assert rank.query_for("unrefined", "q", terms) == "q"


def test_the_command_line_ranks_a_lattice_when_asked_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def fake(split: data.Split, **options: object) -> int:
        seen.update(split=split, **options)
        return 0

    monkeypatch.setattr(rank, "run_lattice", fake)

    assert (
        rank.main(
            [
                "--split",
                "heldout",
                "--lattice",
                "--configs",
                "A1,A2",
                "--variants",
                "question,english",
            ]
        )
        == 0
    )
    assert seen["configs"] == ["A1", "A2"]
    assert seen["variants"] == ["question", "english"]
    assert seen["languages"] == frozenset({"ar"})
    with pytest.raises(SystemExit):
        rank.main(["--split", "heldout", "--lattice", "--configs", "A1", "--variants", "bogus"])


def test_the_lattice_path_honours_the_per_language_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--limit-queries` is used by both paths.

    The lattice path read every query it covered whatever the flag said, so a run meant to be a
    handful of triples ranked a whole configuration's worth — a silent overspend, and it is how a
    one-triple control became a hundred paid calls.
    """
    seen: dict[str, object] = {}

    async def fake(split: data.Split, **options: object) -> int:
        seen.update(split=split, **options)
        return 0

    monkeypatch.setattr(rank, "run_lattice", fake)

    assert (
        rank.main(
            [
                "--split",
                "heldout",
                "--lattice",
                "--configs",
                "A1",
                "--variants",
                "question",
                "--limit-queries",
                "2",
            ]
        )
        == 0
    )
    assert seen["per_language"] == 2


async def test_no_database_is_unrunnable(
    settings: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rank, "load_settings", lambda *_a, **_k: settings.model_copy(update={"database_url": None})
    )

    assert await rank.run(data.Split.HELD_OUT, network="t", per_language=1, resume=False) == 2


def test_the_command_line_parses_its_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    async def fake(split: data.Split, **options: object) -> int:
        seen.update(split=split, **options)
        return 0

    monkeypatch.setattr(rank, "run", fake)

    assert (
        rank.main(["--split", "heldout", "--limit-queries", "3", "--resume", "--network", "x"]) == 0
    )
    assert seen == {
        "split": data.Split.HELD_OUT,
        "network": "x",
        "per_language": 3,
        "resume": True,
    }


# ---------------------------------------------------------------------- the helpers ---


def passage(title: str, document: uuid.UUID) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=document,
        document_title=title,
        text=title,
        disclosure="peer-reviewed or preprint literature",
        score=1.0,
    )


def candidate(title: str, identifier: str) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=identifier,
        title=title,
        text=title,
        language="en",
        kind=DocumentKind.PAPER,
    )


def test_passages_are_mapped_to_works_and_a_work_appears_once() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    candidates = [candidate("First", "doi:1"), candidate("Second", "doi:2")]
    keys = {"doi:1": "k1", "doi:2": "k2"}
    passages = (
        passage("Second", b),
        passage("First", a),
        passage("Second", b),
        passage("First", a),
    )

    works, per_passage = rank.work_order(passages, candidates, keys)

    assert works == ["k2", "k1"]
    assert per_passage == ["k2", "k1", "k2", "k1"]


def test_two_works_sharing_a_title_are_told_apart_by_their_document() -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    candidates = [candidate("Same", "doi:1"), candidate("Same", "doi:2")]
    keys = {"doi:1": "k1", "doi:2": "k2"}

    works, _ = rank.work_order(
        (passage("Same", first), passage("Same", second), passage("Same", first)), candidates, keys
    )

    assert works == ["k1", "k2"]


def test_a_passage_with_no_candidate_is_named_by_its_title_rather_than_lost() -> None:
    works, _ = rank.work_order((passage("Orphan", uuid.uuid4()),), [], {})

    assert works == ["Orphan"]


def test_only_candidates_with_their_text_back_are_ranked_and_the_rest_are_counted() -> None:
    class Text:
        title = "A real title"
        abstract = "A real abstract of the work."
        url = "https://example.org/a"
        language = "en"

    production: dict[str, tuple[data.WorkRef, ...]] = {
        "openalex": (work("has-text", 0, canonical="doi:1"), work("no-text", 1, canonical="doi:2"))
    }

    kept, without = rank.candidates_for(
        production, {("q1", "has-text"): Text()}, query_id="q1", language="ar"
    )

    assert [c.title for c in kept] == ["A real title"]
    assert kept[0].text == "A real abstract of the work."
    # The candidate keeps the language its provider gave the work, not the question's.
    assert kept[0].language == "en"
    assert without == 1
