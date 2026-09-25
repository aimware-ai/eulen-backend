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

import pytest

from eulen.knowledge.evaluation import gold as gold_set
from tools import retrieval_eval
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
    "capability_correctness": 1.0,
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


def _repository_root() -> Path:
    from tests.conftest import REPOSITORY_ROOT

    return REPOSITORY_ROOT


def test_the_default_gold_directory_is_the_committed_one() -> None:
    assert gold_set.default_directory(_repository_root()).name == "v1"
    assert (gold_set.default_directory(_repository_root()) / gold_set.PAIRS_FILE).exists()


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
