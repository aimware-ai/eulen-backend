"""The harness's entry point, and the three outcomes it distinguishes (§10.13, §32.45).

**A breach and a broken gate are different problems**, and the exit codes keep them apart:
`1` is a quality regression and a build that should fail, `2` is a harness that could not
run at all. Collapsing them would let a CI job that silently stopped measuring look exactly
like one that measured and passed — which is the one failure an evaluation gate must not
have.

Tier 1's own scoring runs against real Postgres in `tests/eulen/knowledge/`; what is checked
here is the command around it: what it accepts, what it refuses, and what it reports when it
cannot proceed.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest

from config import Environment, load_settings
from config.base import AppSettings
from tests.conftest import CATALOGUED_CHAT_MODEL
from tools import retrieval_eval
from tools.evaluation import gold as gold_set
from tools.evaluation import relevancy, tier2
from tools.scratch import ScratchDatabase


def _run(
    capsys: pytest.CaptureFixture[str], argv: list[str], *, database_url: str | None = None
) -> tuple[int, dict[str, object]]:
    """Run the command and read its report back.

    `database_url` is set in the environment rather than passed as a flag, because that is
    how the command actually finds a database — through the one configuration surface
    (§32.66) — and a test that reached around it would exercise a path no deployment uses.
    """
    import os

    from config import get_settings

    previous = os.environ.get("DATABASE_URL")
    if database_url is not None:
        os.environ["DATABASE_URL"] = database_url
    get_settings.cache_clear()
    try:
        status = retrieval_eval.main(argv)
    finally:
        if database_url is not None:
            if previous is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = previous
        get_settings.cache_clear()
    printed = capsys.readouterr().out
    return status, json.loads(printed)


def test_the_three_outcomes_are_distinct() -> None:
    assert (
        len({retrieval_eval.EXIT_OK, retrieval_eval.EXIT_BREACH, retrieval_eval.EXIT_UNRUNNABLE})
        == 3
    )


def test_tier_one_without_a_database_is_unrunnable_rather_than_a_breach(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`isolated_environment` strips `DATABASE_URL`, so this is the fresh-checkout case: no
    database, nothing to score against, and a report that says so instead of a zero."""
    status, payload = _run(capsys, ["--tier", "1"])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "DATABASE_URL" in str(payload["error"])


def test_a_malformed_gold_set_is_unrunnable(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A harness that quietly skipped a malformed pair would report a higher score over a
    smaller set — the number would go *up* as the set decayed."""
    (tmp_path / gold_set.MANIFEST_FILE).write_text(
        json.dumps({"version": "broken", "description": "no files beside it"}), encoding="utf-8"
    )

    status, payload = _run(capsys, ["--tier", "1", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert gold_set.CORPUS_FILE in str(payload["error"])


def test_tier_two_refuses_arabic_without_a_recorded_judge_agreement(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """§32.45's obligation reaches the command line: the run errors rather than footnoting
    numbers that look like evidence and are not."""
    _minimal_gold(tmp_path)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "judge_agreement.json" in str(payload["error"])


def _minimal_gold(directory: Path) -> None:
    """The smallest valid gold set on disk, with no `answers.jsonl`."""
    (directory / gold_set.MANIFEST_FILE).write_text(
        json.dumps({"version": "v", "description": "d"}), encoding="utf-8"
    )
    (directory / gold_set.CORPUS_FILE).write_text(
        json.dumps(
            {
                "id": "d",
                "title": "t",
                "language": "en",
                "kind": "book",
                "source": "s",
                "licence": "l",
                "chunks": [{"id": "c", "text": "a passage about mitosis"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (directory / gold_set.PAIRS_FILE).write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {
                    "id": "en-1",
                    "query": "q",
                    "language": "en",
                    "relevant_chunk_ids": ["c"],
                    "supporting_quote": "mitosis",
                },
                {
                    "id": "ar-1",
                    "query": "q",
                    "language": "ar",
                    "relevant_chunk_ids": ["c"],
                    "supporting_quote": "mitosis",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )


def test_tier_two_needs_answers_a_generation_pass_produced(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Tier 2 judges *answers*, so a generation pass has to have produced them — generating
    them inside the harness would mean the judge scored a pipeline assembled for the
    occasion rather than the one that ships.

    **Over a gold directory this test builds**, not the repository's own: the real set now
    carries an `answers.jsonl` that `tools/gold_answers.py` wrote, so asserting the refusal
    against it would only hold until the day a generation pass had been run.
    """
    _minimal_gold(tmp_path)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path), "--language", "en"])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "answers.jsonl" in str(payload["error"])


MINIMAL_CORPUS = (
    {
        "id": "en-doc",
        "title": "Cell biology",
        "language": "en",
        "kind": "book",
        "source": "a real open-access journal",
        "licence": "CC BY",
        "university": "University of Jordan",
        "major": "Biology",
        "chunks": [
            {
                "id": "en-c0",
                "text": (
                    "Mitosis separates the chromosomes in a cell nucleus into two identical sets."
                ),
            }
        ],
    },
    {
        "id": "ar-doc",
        "title": "علم الخلية",
        "language": "ar",
        "kind": "book",
        "source": "a real open-access journal",
        "licence": "CC BY",
        "chunks": [
            {
                "id": "ar-c0",
                "text": ("الانقسام المتساوي يفصل الكروموسومات إلى مجموعتين."),
            }
        ],
    },
    {
        "id": "uncleared-doc",
        "title": "An uncleared textbook",
        "language": "en",
        "kind": "book",
        "source": "a real open-access journal",
        "licence": "CC BY",
        "licence_cleared": False,
        "chunks": [{"id": "uncleared-c0", "text": "Mitosis separates the chromosomes."}],
    },
)

MINIMAL_PAIRS = (
    {
        "id": "en-1",
        "query": "how does mitosis separate chromosomes",
        "language": "en",
        "relevant_chunk_ids": ["en-c0"],
        "supporting_quote": "separates the chromosomes",
        "expected_silo": "university_major",
        "university": "University of Jordan",
        "major": "Biology",
    },
    {
        "id": "ar-1",
        "query": "الانقسام المتساوي",
        "language": "ar",
        "relevant_chunk_ids": ["ar-c0"],
        "supporting_quote": "الكروموسومات",
    },
)


TIER_ONE_FLOORS: dict[str, float] = {
    "recall_at_k": 0.5,
    "ndcg_at_k": 0.0,
    "silo_correctness": 0.0,
    "citation_verifiability": 0.0,
    "answerable_grounding_rate": 0.0,
    "unanswerable_fallback_rate": 0.0,
    "capability_correctness": 1.0,
    "evidence_reference_cited": 1.0,
}
"""Every floor Tier 1 checks.

A partial mapping is no longer a partial gate — an absent floor is a breach — so a fixture
that means "this run should pass" has to say so for every metric.
"""


def _write_gold(directory: Path, *, thresholds: dict[str, float]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / gold_set.MANIFEST_FILE).write_text(
        json.dumps({"version": "tiny", "description": "a two-pair set", "thresholds": thresholds}),
        encoding="utf-8",
    )
    (directory / gold_set.CORPUS_FILE).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in MINIMAL_CORPUS),
        encoding="utf-8",
    )
    (directory / gold_set.PAIRS_FILE).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in MINIMAL_PAIRS),
        encoding="utf-8",
    )
    return directory


def _tier_one_answers(directory: Path) -> None:
    """Recorded answers whose one citation verifies and rests on the pair's gold evidence, so
    the evidence audit Tier 1 runs over them passes."""
    rows = (
        ("en-1", "en", "Mitosis separates the chromosomes.", "separates the chromosomes"),
        ("ar-1", "ar", "تنفصل الكروموسومات أثناء الانقسام.", "الكروموسومات"),
    )
    (directory / "answers.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "pair_id": pair_id,
                    "language": language,
                    "question": "q",
                    "answer": f'"{reference}" [1].',
                    "retrieved_contexts": [f"(1) course material — Mitosis\n{passage}"],
                    "reference": reference,
                },
                ensure_ascii=False,
            )
            + "\n"
            for pair_id, language, passage, reference in rows
        ),
        encoding="utf-8",
    )


def test_tier_one_scores_a_set_end_to_end(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, postgres_url: str
) -> None:
    """The command, end to end, against real Postgres: it builds a database of its own,
    migrates it, loads the corpus through the product's own write path, scores, and drops
    it.

    A tiny set rather than the committed one, because what is checked here is the *command*
    — the database lifecycle, the per-language report, the exit code — and the committed
    set's real numbers are what the CI gate measures.
    """
    gold = _write_gold(tmp_path / "tiny", thresholds=TIER_ONE_FLOORS)
    _tier_one_answers(gold)

    status, payload = _run(capsys, ["--tier", "1", "--gold", str(gold)], database_url=postgres_url)

    assert status == retrieval_eval.EXIT_OK
    assert payload["breaches"] == []
    per_language = payload["per_language"]
    assert isinstance(per_language, dict)
    assert set(per_language) == {"en", "ar"}
    assert payload["capability_correctness"] == 1.0


def test_an_unreachable_threshold_is_a_breach_rather_than_a_crash(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, postgres_url: str
) -> None:
    """Exit `1`: a quality regression, and a build that should fail."""
    gold = _write_gold(tmp_path / "strict", thresholds={**TIER_ONE_FLOORS, "recall_at_k": 1.01})

    status, payload = _run(capsys, ["--tier", "1", "--gold", str(gold)], database_url=postgres_url)

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"]


def test_tier_one_without_recorded_answers_is_a_breach(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, postgres_url: str
) -> None:
    """No `answers.jsonl` means no answer's evidence was audited, which is not a pass."""
    gold = _write_gold(tmp_path / "unanswered", thresholds=TIER_ONE_FLOORS)

    status, payload = _run(capsys, ["--tier", "1", "--gold", str(gold)], database_url=postgres_url)

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        f"no answers.jsonl in {gold}, so no recorded answer's evidence was audited"
    ]


def _repository_root() -> Path:
    from tests.conftest import REPOSITORY_ROOT

    return REPOSITORY_ROOT


def test_the_default_gold_directory_is_the_committed_one() -> None:
    directory = gold_set.default_directory(_repository_root())

    assert directory.name == gold_set.CURRENT_VERSION
    assert (directory / gold_set.PAIRS_FILE).exists()
    # The directory the harness loads and the version its manifest stamps are the same one, so
    # a bump that moved the default without the data (or the reverse) cannot pass silently.
    assert gold_set.load(directory).manifest.version == directory.name


def test_the_parser_accepts_only_the_two_tiers() -> None:
    with pytest.raises(SystemExit):
        retrieval_eval.main(["--tier", "3"])


def test_a_scratch_database_name_is_never_the_configured_one() -> None:
    """A harness run must never truncate a developer's working data."""
    configured = "postgresql://eulen@localhost:5432/eulen"
    first = ScratchDatabase(configured, prefix="eulen_eval")
    second = ScratchDatabase(configured, prefix="eulen_eval")
    assert first.name.startswith("eulen_eval_")
    assert first.name != second.name
    assert first.url.endswith(f"/{first.name}")
    assert "/eulen" not in first.url.removesuffix(f"/{first.name}").split("@", 1)[1]


def _answers(directory: Path) -> None:
    rows = (
        ("en-1", "en", "Mitosis yields two identical nuclei."),
        ("ar-1", "ar", "الانقسام المتساوي ينتج نواتين متطابقتين."),
    )
    (directory / "answers.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "pair_id": pair_id,
                    "language": language,
                    "question": "q",
                    "answer": answer,
                    "retrieved_contexts": ["a passage about mitosis"],
                    "reference": "r",
                },
                ensure_ascii=False,
            )
            + "\n"
            for pair_id, language, answer in rows
        ),
        encoding="utf-8",
    )


def _tier_two_settings(api_settings: AppSettings, **overrides: object) -> AppSettings:
    return api_settings.model_copy(
        update={
            "inference_base_url": "https://inference.recorded/v1",
            "inference_model": CATALOGUED_CHAT_MODEL,
            "inference_api_key": "recorded-key",
            "analytics_api_url": "https://analytics.recorded",
            "analytics_token": "recorded-token",
            **overrides,
        }
    )


@pytest.mark.parametrize(
    "overrides",
    [{"inference_model": None}, {"inference_api_key": None}],
    ids=["no-model", "no-key"],
)
def test_tier_two_without_a_usable_provider_is_unrunnable(
    api_settings: AppSettings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    """A missing key is as unconfigured as a missing model: the SDK refuses to build a
    client without one, and that refusal must be exit 2, not a traceback read as a breach."""
    _minimal_gold(tmp_path)
    _answers(tmp_path)
    settings = _tier_two_settings(api_settings, **overrides)
    monkeypatch.setattr(retrieval_eval, "load_settings", lambda environment: settings)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path), "--language", "en"])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "not configured" in str(payload["error"])


def test_a_judge_that_answers_nothing_usable_is_a_breach_and_its_spend_is_filed(
    api_settings: AppSettings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The whole Tier-2 command over a recorded provider that answers every judge prompt
    with prose no metric can parse. Nothing is scored, so the run is a breach — never a
    pass over zero judgments — and the tokens the provider did bill reach §25.2's stream
    under `retrieval_eval_tier2` (§32.72)."""
    from tests.tools.recorded import RecordedModel, RecordedWeb, install

    _minimal_gold(tmp_path)
    _answers(tmp_path)
    # Every floor configured, so what the run reports is the missing scores themselves.
    floors = {f"tier2_{metric}": 0.5 for metric in tier2.METRICS} | {
        tier2.MINIMUM_COVERAGE: 0.9,
        tier2.MINIMUM_RETRIEVAL: 0.5,
    }
    (tmp_path / gold_set.MANIFEST_FILE).write_text(
        json.dumps({"version": "v", "description": "d", "thresholds": floors}), encoding="utf-8"
    )
    settings = _tier_two_settings(api_settings)
    monkeypatch.setattr(retrieval_eval, "load_settings", lambda environment: settings)
    ledger: list[dict[str, object]] = []

    def analytics(request: httpx2.Request) -> httpx2.Response:
        ledger.extend(json.loads(line) for line in request.content.decode().splitlines())
        return httpx2.Response(202, json={"successful_rows": 1})

    model = RecordedModel(answer=lambda body: "I would rather not say.")
    install(monkeypatch, RecordedWeb(extra={"analytics.recorded": analytics}), model)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path), "--language", "en"])

    assert status == retrieval_eval.EXIT_BREACH
    breaches = payload["breaches"]
    assert isinstance(breaches, list)
    arabic, *english = breaches
    # An English-only run is not a pass either: §22.1 requires both languages.
    assert str(arabic).startswith("ar has no samples")
    assert english == [f"en.{metric} produced no score" for metric in sorted(tier2.METRICS)]
    assert model.requests
    # The Arabic answer was filtered out before the judge saw anything.
    assert "الانقسام" not in json.dumps(model.requests, ensure_ascii=False)
    spend = payload["spend"]
    assert isinstance(spend, dict)
    assert spend["activity"] == "retrieval_eval_tier2"
    assert spend["calls"] == len(model.requests)
    [row] = ledger
    assert row["activity"] == "retrieval_eval_tier2"
    assert row["user_id"] is None
    assert row["input_tokens"] == spend["input_tokens"]


# ---------------------------------------- Tier 2's release gate, through the command ---

FLOORS = {
    **{f"tier2_{metric}": 0.5 for metric in tier2.METRICS},
    tier2.MINIMUM_COVERAGE: 0.9,
    tier2.MINIMUM_RETRIEVAL: 0.5,
}


class _Scripted:
    """A `ragas` metric that scores 0.95, except for the samples it is told to fail."""

    def __init__(self, failing: set[str]) -> None:
        self.failing = failing

    async def ascore(self, **kwargs: object) -> object:
        if str(kwargs["user_input"]).removeprefix("q ") in self.failing:
            raise RuntimeError("the judge could not answer")
        return type("MetricResult", (), {"value": 0.95})()


def _tier_two_run(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    count: int,
    empty: int = 0,
    failing: dict[str, set[str]] | None = None,
    thresholds: dict[str, float] | None = None,
) -> None:
    """A complete two-language Tier-2 run over a judge that fails exactly where told.

    Arabic is validated for the configuration under test, so what the command decides is the
    run itself; `build_judge` is replaced because the metrics' behaviour is the variable, and
    the spend is not recorded because no provider was called.
    """
    _minimal_gold(directory)
    (directory / gold_set.MANIFEST_FILE).write_text(
        json.dumps(
            {
                "version": "v",
                "description": "d",
                "thresholds": FLOORS if thresholds is None else thresholds,
            }
        ),
        encoding="utf-8",
    )
    settings = _tier_two_settings(load_settings(Environment.TEST))
    (directory / tier2.AGREEMENT_FILE).write_text(
        json.dumps(
            {
                "agreement": {"ar": 0.9},
                "judge_model": settings.inference_model,
                "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
                "relevancy_instrument": relevancy.INSTRUMENT,
            }
        ),
        encoding="utf-8",
    )
    rows = [
        {
            "pair_id": f"{language}-{number}",
            "language": language,
            "question": f"q {language}-{number}",
            "answer": "an answer",
            "retrieved_contexts": [] if number < empty else ["a passage"],
            "reference": "r",
        }
        for language in ("en", "ar")
        for number in range(count)
    ]
    (directory / "answers.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    scripted = failing or {}

    async def no_spend(_settings: object, _usage: object) -> dict[str, object]:
        return {}

    monkeypatch.setattr(retrieval_eval, "load_settings", lambda environment: settings)
    monkeypatch.setattr(retrieval_eval, "record_tier2_spend", no_spend)
    monkeypatch.setattr(
        tier2,
        "build_judge",
        lambda **_: {metric: _Scripted(scripted.get(metric, set())) for metric in tier2.METRICS},
    )


def _everything(count: int = 100) -> set[str]:
    return {f"{language}-{number}" for language in ("en", "ar") for number in range(count)}


def test_a_complete_tier_two_run_over_its_floors_exits_zero(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Turns that retrieved nothing are not judge failures, so they cannot block a release."""
    _tier_two_run(tmp_path, monkeypatch, count=20, empty=5)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_OK
    assert payload["breaches"] == []
    english = payload["per_language"]["en"]  # type: ignore[index]
    assert english["eligible"] == {
        "answer_relevancy": 20,
        "context_precision": 15,
        "context_recall": 15,
        "faithfulness": 15,
    }
    assert english["scored"] == english["eligible"]
    assert payload["judge_calls"] == 2 * (20 + 3 * 15)


def test_a_tier_two_run_that_lost_nine_in_ten_judge_calls_blocks_the_release(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """**The reproduced defect, end to end.** Ten of a hundred samples scored per language and
    metric, every surviving mean over its floor, and the command used to exit zero."""
    survivors = {
        f"{language}-{number}" for language in ("en", "ar") for number in range(0, 100, 10)
    }
    _tier_two_run(
        tmp_path,
        monkeypatch,
        count=100,
        failing=dict.fromkeys(tier2.METRICS, _everything() - survivors),
    )

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        f"{language}.{metric} scored 10 of 100 eligible samples (0.1000) < 0.9000 minimum coverage"
        for language in ("ar", "en")
        for metric in sorted(tier2.METRICS)
    ]


def test_a_tier_two_run_in_which_nothing_scored_blocks_the_release(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _tier_two_run(
        tmp_path,
        monkeypatch,
        count=20,
        failing=dict.fromkeys(tier2.METRICS, _everything(20)),
    )

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        f"{language}.{metric} produced no score"
        for language in ("ar", "en")
        for metric in sorted(tier2.METRICS)
    ]
    assert payload["per_language"]["ar"]["scored"] == dict.fromkeys(  # type: ignore[index]
        tier2.METRICS, 0
    )


def test_one_language_and_metric_short_of_the_minimum_blocks_the_release(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each cell is held to the minimum alone: Arabic faithfulness at 50% fails the run while
    English and the other three Arabic metrics sit at full coverage."""
    _tier_two_run(
        tmp_path,
        monkeypatch,
        count=20,
        failing={tier2.FAITHFULNESS: {f"ar-{number}" for number in range(10)}},
    )

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        "ar.faithfulness scored 10 of 20 eligible samples (0.5000) < 0.9000 minimum coverage"
    ]


def test_a_tier_two_run_in_which_most_turns_retrieved_nothing_blocks_the_release(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """**The hole coverage leaves, end to end.** Fifteen of twenty turns per language retrieved
    nothing, the five that did were all scored and sat over every floor, and the command exited
    zero. The report still states what was asked: five eligible, five scored."""
    _tier_two_run(tmp_path, monkeypatch, count=20, empty=15)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        f"{language} retrieved passages for 5 of 20 samples (0.2500) < 0.5000 minimum retrieval"
        for language in ("ar", "en")
    ]
    english = payload["per_language"]["en"]  # type: ignore[index]
    assert english["retrieved"] == 5
    assert english["scored"]["faithfulness"] == english["eligible"]["faithfulness"] == 5


def test_a_manifest_without_the_minimums_blocks_the_release(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    quality_only = {
        name: floor
        for name, floor in FLOORS.items()
        if name not in (tier2.MINIMUM_COVERAGE, tier2.MINIMUM_RETRIEVAL)
    }
    _tier_two_run(tmp_path, monkeypatch, count=20, thresholds=quality_only)

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_BREACH
    assert payload["breaches"] == [
        f"{language} has no configured {key} minimum"
        for language in ("ar", "en")
        for key in (tier2.MINIMUM_COVERAGE, tier2.MINIMUM_RETRIEVAL)
    ]


def test_a_judge_validated_on_another_configuration_is_unrunnable_rather_than_a_breach(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The exception went uncaught, and Python exits `1` on one: a broken gate read as a quality
    regression, which is the confusion `EXIT_UNRUNNABLE` exists to prevent."""
    _tier_two_run(tmp_path, monkeypatch, count=2)
    (tmp_path / tier2.AGREEMENT_FILE).write_text(
        json.dumps(
            {
                "agreement": {"ar": 0.9},
                "judge_model": "another/judge",
                "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
                "relevancy_instrument": relevancy.INSTRUMENT,
            }
        ),
        encoding="utf-8",
    )

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "another configuration" in str(payload["error"])


@pytest.mark.parametrize(
    "line",
    [
        "this is not json",
        json.dumps({"pair_id": "en-0", "language": "en"}),
        json.dumps(
            {
                "pair_id": "en-0",
                "language": "en",
                "question": "q",
                "answer": "a",
                "retrieved_contexts": None,
                "reference": "r",
            }
        ),
    ],
    ids=["not-json", "missing-fields", "contexts-not-a-list"],
)
def test_a_malformed_answers_file_is_unrunnable_rather_than_a_breach(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    line: str,
) -> None:
    """A traceback exits `1`, which reads as a breach; a file the gate cannot read is a broken
    gate, and says so."""
    _tier_two_run(tmp_path, monkeypatch, count=2)
    with (tmp_path / "answers.jsonl").open("a", encoding="utf-8") as answers:
        answers.write(line + "\n")

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert "answers.jsonl" in str(payload["error"])


@pytest.mark.parametrize(
    "content",
    [
        "this is not json",
        "[]",
        json.dumps({"agreement": []}),
        json.dumps({"agreement": {"ar": "high"}}),
    ],
    ids=["not-json", "not-an-object", "agreement-not-an-object", "rate-not-a-number"],
)
def test_a_malformed_judge_agreement_file_is_unrunnable_rather_than_a_breach(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str,
) -> None:
    """The same confusion from the other file the gate reads: a traceback exits `1`."""
    _tier_two_run(tmp_path, monkeypatch, count=2)
    (tmp_path / tier2.AGREEMENT_FILE).write_text(content, encoding="utf-8")

    status, payload = _run(capsys, ["--tier", "2", "--gold", str(tmp_path)])

    assert status == retrieval_eval.EXIT_UNRUNNABLE
    assert tier2.AGREEMENT_FILE in str(payload["error"])
