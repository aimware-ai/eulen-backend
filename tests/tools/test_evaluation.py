"""§29.2's non-optional bilingual retrieval evaluation, and the harness that produces it
(§10.13, §32.45).

*"Bilingual retrieval evaluation — per-language retrieval scores, reported separately."*
That is the named test, and it has two halves: the gold set really is half Arabic and the
harness really reports the two apart. Both are asserted here, because a set that drifted to
English would satisfy every threshold while measuring half the product (§22.1).

The metric functions are checked against hand-computable cases rather than against
themselves — an evaluation harness whose own arithmetic is only verified by its own output
is a harness that agrees with whatever it does.
"""

from __future__ import annotations

import ast
import contextlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPOSITORY_ROOT
from tools.evaluation import gold as gold_set
from tools.evaluation import relevancy, tier1, tier2
from tools.evaluation.gold import (
    GoldChunk,
    GoldDocument,
    GoldPair,
    GoldSet,
    GoldSetError,
    Manifest,
    SiloExpectation,
)

GOLD = gold_set.default_directory(REPOSITORY_ROOT)


@pytest.fixture(scope="module")
def loaded() -> GoldSet:
    return gold_set.load(GOLD)


# ------------------------------------------------------- the set that ships, as data ---


def test_the_gold_set_loads_and_validates(loaded: GoldSet) -> None:
    """`load` validates on the way out, so this failing means the committed set is one the
    harness cannot score honestly — every check it runs corresponds to a way the *number*
    could be wrong rather than the data merely being untidy."""
    assert loaded.manifest.version == gold_set.CURRENT_VERSION
    assert loaded.pairs


def test_the_set_is_half_english_and_half_arabic(loaded: GoldSet) -> None:
    """§10.13's requirement, and §22.1's reason for it.

    Balanced to within one pair rather than exactly equal. v2 removed the one pair (`ar-065`)
    that had been counted as Arabic but is Persian (C2), and restoring an exact split would
    mean either fabricating a replacement or discarding a valid English pair. Both languages
    are still measured at full weight and neither may fall below 100, which is the drift this
    assertion exists to catch: a set that had slid to one language would break both bounds.
    """
    counts = gold_set.counts(loaded)

    assert abs(counts["en"] - counts["ar"]) <= 1
    assert min(counts["en"], counts["ar"]) >= 100


def test_the_set_is_at_the_size_section_ten_thirteen_asks_for(loaded: GoldSet) -> None:
    """~200–300 pairs. Below that the per-language means move on a handful of queries, and
    a threshold measured on them is noise with a decimal point."""
    assert 200 <= len(loaded.pairs) <= 300


def test_every_document_records_where_it_came_from(loaded: GoldSet) -> None:
    """§32.45 rules out synthesised sets, and the only thing that makes that rule
    enforceable rather than aspirational is that every document says where it came from."""
    for document in loaded.documents:
        assert document.source
        assert document.licence


def test_the_set_carries_an_uncleared_document(loaded: GoldSet) -> None:
    """§10.3.1's gate needs a document that is indexed and can never be returned; a gate
    exercised only by unit-test doubles is a gate the real query is not proved to apply."""
    assert any(not document.licence_cleared for document in loaded.documents)


def test_no_pair_depends_on_an_uncleared_document(loaded: GoldSet) -> None:
    """Otherwise recall would score zero for a reason that is correct behaviour."""
    uncleared = {
        chunk.id
        for document in loaded.documents
        if not document.licence_cleared
        for chunk in document.chunks
    }
    for pair in loaded.pairs:
        assert not (set(pair.relevant_chunk_ids) & uncleared)


def test_the_thresholds_ship_with_the_set(loaded: GoldSet) -> None:
    """A floor is only meaningful beside the pairs it was measured over, so lowering one is
    a visible edit to a data file rather than a constant somebody adjusted until the build
    went green."""
    assert set(loaded.manifest.thresholds) >= {
        "recall_at_k",
        "ndcg_at_k",
        "silo_correctness",
        "citation_verifiability",
        "answerable_grounding_rate",
        "unanswerable_fallback_rate",
        "capability_correctness",
    }


def test_the_set_documents_what_it_is_not_yet() -> None:
    """The gap between this set and §10.13's "drawn from real course material" is stated
    where a reader will find it, rather than left as an assumption."""
    readme = (GOLD.parent / "README.md").read_text(encoding="utf-8")

    assert "What this set is not yet" in readme
    assert "title-as-query" in readme.replace("Title-as-query", "title-as-query")


# --------------------------------------------------------------- what `validate` refuses ---


def _minimal(**overrides: object) -> GoldSet:
    chunk = GoldChunk(id="c1", text="Mitosis separates the chromosomes.")
    document = GoldDocument(
        id="d1",
        title="A textbook",
        language="en",
        kind="book",
        chunks=(chunk,),
        source="a real journal",
        licence="CC BY",
    )
    pairs = overrides.pop(
        "pairs",
        (
            GoldPair(
                id="en-1",
                query="mitosis",
                language="en",
                relevant_chunk_ids=("c1",),
                supporting_quote="separates the chromosomes",
            ),
            GoldPair(
                id="ar-1",
                query="الانقسام",
                language="ar",
                relevant_chunk_ids=("c1",),
                supporting_quote="separates the chromosomes",
            ),
        ),
    )
    return GoldSet(
        manifest=Manifest(version="test", description="test"),
        documents=(document,),
        pairs=pairs,  # type: ignore[arg-type]
    )


def test_a_valid_minimal_set_passes() -> None:
    _minimal().validate()


def test_a_pair_naming_an_unknown_chunk_is_refused() -> None:
    """It would score zero recall forever, so the measurement degrades while looking like a
    regression in the pipeline."""
    with pytest.raises(GoldSetError):
        _minimal(
            pairs=(
                GoldPair(
                    id="en-1",
                    query="q",
                    language="en",
                    relevant_chunk_ids=("nope",),
                    supporting_quote="separates",
                ),
            )
        ).validate()


def test_a_quote_that_is_not_in_its_chunk_is_refused() -> None:
    """Citation-verifiability would report a retrieval failure for a labelling one."""
    with pytest.raises(GoldSetError):
        _minimal(
            pairs=(
                GoldPair(
                    id="en-1",
                    query="q",
                    language="en",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="words the chunk does not contain",
                ),
                GoldPair(
                    id="ar-1",
                    query="q",
                    language="ar",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates the chromosomes",
                ),
            )
        ).validate()


def test_a_set_with_no_arabic_pairs_is_refused() -> None:
    """The per-language split becomes an aggregate, which is exactly what §22.1 makes
    insufficient."""
    with pytest.raises(GoldSetError):
        _minimal(
            pairs=(
                GoldPair(
                    id="en-1",
                    query="q",
                    language="en",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                ),
            )
        ).validate()


def test_an_unrecognised_silo_expectation_is_refused() -> None:
    """It would otherwise fall through to a default and score the wrong layer as correct."""
    with pytest.raises(GoldSetError):
        _minimal(
            pairs=(
                GoldPair(
                    id="en-1",
                    query="q",
                    language="en",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                    expected_silo="global_index",
                ),
                GoldPair(
                    id="ar-1",
                    query="q",
                    language="ar",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                ),
            )
        ).validate()


def test_a_pair_in_a_language_the_harness_does_not_score_is_refused() -> None:
    """It would be counted in no language at all — absent from `counts` and from every
    per-language metric — which is how a mislabelled pair goes unnoticed rather than reported.
    The label it carries is the one thing a structural check *can* see."""
    with pytest.raises(GoldSetError):
        _minimal(
            pairs=(
                GoldPair(
                    id="en-1",
                    query="q",
                    language="en",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                ),
                GoldPair(
                    id="ar-1",
                    query="q",
                    language="ar",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                ),
                GoldPair(
                    id="fa-1",
                    query="q",
                    language="fa",
                    relevant_chunk_ids=("c1",),
                    supporting_quote="separates",
                ),
            )
        ).validate()


def test_duplicate_ids_and_an_unlabelled_pair_are_refused_together() -> None:
    """A duplicate id makes two rows one and silently shrinks the set; a pair with no
    relevant chunk can never be scored. Every problem is named in one refusal, so a
    hand-edited set is fixed in one pass rather than one error at a time."""
    pair = GoldPair(
        id="en-1",
        query="q",
        language="en",
        relevant_chunk_ids=(),
        supporting_quote="separates",
    )
    duplicated = _minimal(pairs=(pair, pair))

    with pytest.raises(GoldSetError) as refused:
        duplicated.validate()

    message = str(refused.value)
    assert "duplicate pair ids: en-1" in message
    assert "pair en-1 labels no relevant chunk" in message
    assert "the set holds no ar pairs" in message


@pytest.mark.parametrize(
    ("pairs_file", "message"),
    [
        (None, "missing pairs.jsonl"),
        ('{"id": "en-1"\n', "line 1 is not valid JSON"),
        ('\n["a list"]\n', "line 2 is not a JSON object"),
    ],
    ids=["absent", "malformed", "not-an-object"],
)
def test_a_pairs_file_that_cannot_be_read_is_refused_by_line(
    tmp_path: Path, pairs_file: str | None, message: str
) -> None:
    """A hand-edited JSONL file fails where the edit went wrong, and says which line."""
    (tmp_path / gold_set.MANIFEST_FILE).write_text(
        json.dumps({"version": "v", "description": "d"}), encoding="utf-8"
    )
    (tmp_path / gold_set.CORPUS_FILE).write_text(
        json.dumps(
            {
                "id": "d",
                "title": "t",
                "language": "en",
                "kind": "book",
                "source": "s",
                "licence": "l",
                "chunks": [{"id": "c", "text": "a passage"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    if pairs_file is not None:
        (tmp_path / gold_set.PAIRS_FILE).write_text(pairs_file, encoding="utf-8")

    with pytest.raises(GoldSetError, match=message):
        gold_set.load(tmp_path)


# ------------------------------------------------------------------- the metrics ---


def test_recall_counts_only_the_top_k() -> None:
    relevant = frozenset({uuid.UUID(int=1), uuid.UUID(int=2)})
    ranked = [uuid.UUID(int=1), uuid.UUID(int=9), uuid.UUID(int=2)]

    assert tier1.recall(ranked, relevant, 3) == 1.0
    assert tier1.recall(ranked, relevant, 2) == 0.5


def test_ndcg_rewards_the_right_passage_ranked_higher() -> None:
    """The failure `recall@k` alone cannot see: the passage came back and nothing will read
    it, because five irrelevant ones sit above it."""
    relevant = frozenset({uuid.UUID(int=1)})
    first = tier1.ndcg([uuid.UUID(int=1), uuid.UUID(int=9)], relevant, 8)
    second = tier1.ndcg([uuid.UUID(int=9), uuid.UUID(int=1)], relevant, 8)

    assert first == 1.0
    assert first > second > 0.0


def test_a_pair_whose_labels_are_all_missing_scores_zero_not_one() -> None:
    """Scoring it perfect would reward exactly the decay `GoldSet.validate` exists to
    prevent."""
    assert tier1.ndcg([uuid.UUID(int=1)], frozenset(), 8) == 0.0
    assert tier1.recall([uuid.UUID(int=1)], frozenset(), 8) == 0.0


def test_a_global_expectation_is_satisfied_by_anything(loaded: GoldSet) -> None:
    """The global index is the fallback covering everything (§4.4.4), so nothing is wrongly
    scoped relative to it."""
    pair = GoldPair(
        id="x",
        query="q",
        language="en",
        relevant_chunk_ids=(),
        supporting_quote="",
        expected_silo=SiloExpectation.GLOBAL,
    )

    assert tier1.silo_correct(pair, loaded, [loaded.documents[0].id])


def test_retrieving_nothing_is_never_silo_correct(loaded: GoldSet) -> None:
    pair = GoldPair(id="x", query="q", language="en", relevant_chunk_ids=(), supporting_quote="")

    assert not tier1.silo_correct(pair, loaded, [])


def test_the_report_gates_per_language_rather_than_in_aggregate() -> None:
    """A run whose English scores rose by more than its Arabic scores fell would pass an
    aggregate gate while shipping an Arabic regression."""
    from datetime import UTC, datetime

    strong = tier1.Scores(
        pairs=10,
        recall_at_k=0.99,
        ndcg_at_k=0.99,
        silo_correctness=0.99,
        citation_verifiability=0.99,
    )
    weak = tier1.Scores(
        pairs=10,
        recall_at_k=0.10,
        ndcg_at_k=0.10,
        silo_correctness=0.10,
        citation_verifiability=0.10,
    )
    report = tier1.Report(
        version="test",
        at=datetime.now(UTC),
        k=8,
        per_language={"en": strong, "ar": weak},
        overall=strong,
        capability=(),
    )

    floors = {
        "recall_at_k": 0.5,
        "ndcg_at_k": 0.0,
        "silo_correctness": 0.0,
        "citation_verifiability": 0.0,
        "answerable_grounding_rate": 0.0,
        "unanswerable_fallback_rate": 0.0,
        "capability_correctness": 0.0,
    }

    breaches = report.failures(floors)

    assert any(breach.startswith("ar.") for breach in breaches)
    assert not any(breach.startswith("en.") for breach in breaches)


def test_tier_one_treats_a_missing_floor_as_a_breach() -> None:
    """A gate that stops checking a metric must not stay green. Deleting a key from the
    manifest used to silently disable that metric's floor — the same defect Tier 2 carried
    live, latent here only because the manifest happens to carry every key."""
    scores = tier1.Scores(
        pairs=1,
        recall_at_k=1.0,
        ndcg_at_k=1.0,
        silo_correctness=1.0,
        citation_verifiability=1.0,
    )
    report = tier1.Report(
        version="test",
        at=datetime.now(UTC),
        k=8,
        per_language={"en": scores, "ar": scores},
        overall=scores,
        capability=(),
    )

    breaches = report.failures({})

    assert any("has no configured floor" in breach for breach in breaches)


def test_the_two_relevance_rates_count_the_side_of_the_floor_they_name() -> None:
    """The floor's contract in two inequalities: a pair grounds when its strongest absolute
    relevance clears `RELEVANCE_FLOOR`, and falls through when the corpus without its own
    document stays strictly beneath it. The boundary itself grounds (a score at the floor
    is a result — `rank` gates with `>=`), which is what makes the two rates complements
    of one decision rather than two views of a gap."""
    scores = tier1._aggregate(
        [
            tier1.PairResult(
                pair_id="a",
                language="en",
                found=True,
                recall=1.0,
                ndcg=1.0,
                silo_correct=True,
                quote_verifiable=True,
                answerable_relevance=tier1.RELEVANCE_FLOOR,
                unanswerable_relevance=tier1.RELEVANCE_FLOOR - 0.01,
            ),
            tier1.PairResult(
                pair_id="b",
                language="en",
                found=False,
                recall=0.0,
                ndcg=0.0,
                silo_correct=False,
                quote_verifiable=False,
                answerable_relevance=tier1.RELEVANCE_FLOOR - 0.01,
                unanswerable_relevance=tier1.RELEVANCE_FLOOR,
            ),
        ]
    )

    assert scores.answerable_grounding_rate == 0.5
    assert scores.unanswerable_fallback_rate == 0.5


async def test_the_capability_fixtures_force_each_condition() -> None:
    """§10.13's capability-state metric. A source that started reporting `empty` when it
    means `error` retrieves exactly as well as it did, so no ranking metric can see it."""
    checks = await tier1.check_capability_states(None)  # type: ignore[arg-type]

    assert checks
    assert all(check.correct for check in checks)


# ------------------------------------------------------- Tier 2's standing obligation ---

_JUDGE = {"judge_model": "judge/model"}
_VALIDATED = {
    **_JUDGE,
    "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
    "relevancy_instrument": relevancy.INSTRUMENT,
}
"""What a validation of the running judge records: its model, its reasoning level and the grade
it ran."""


def test_an_arabic_run_is_refused_without_a_recorded_judge_agreement(tmp_path: Path) -> None:
    """§32.45's obligation, refused rather than warned about: an unvalidated Arabic judge
    produces numbers that look like evidence and are not."""
    with pytest.raises(tier2.ArabicJudgeUnvalidatedError):
        tier2.require_validated_judge(tmp_path, ["en", "ar"], **_JUDGE)


def test_an_english_run_needs_no_agreement_file(tmp_path: Path) -> None:
    """The asymmetry is the obligation's own: the judge prompts and the models behind them
    are tuned and published in English."""
    assert tier2.require_validated_judge(tmp_path, ["en"], **_JUDGE) == {}


def test_a_judge_below_the_floor_is_refused(tmp_path: Path) -> None:
    (tmp_path / tier2.AGREEMENT_FILE).write_text(
        json.dumps({"agreement": {"ar": 0.4}, **_JUDGE}), encoding="utf-8"
    )

    with pytest.raises(tier2.JudgeNotCalibratedError):
        tier2.require_validated_judge(tmp_path, ["ar"], **_JUDGE)


def test_a_validated_judge_is_accepted(tmp_path: Path) -> None:
    (tmp_path / tier2.AGREEMENT_FILE).write_text(
        json.dumps({"agreement": {"ar": 0.82}, **_VALIDATED}), encoding="utf-8"
    )

    assert tier2.require_validated_judge(tmp_path, ["ar"], **_JUDGE) == {"ar": 0.82}


@pytest.mark.parametrize(
    "recorded",
    [
        {**_VALIDATED, "judge_model": "another/judge"},
        {**_VALIDATED, "relevancy_instrument": "0123456789abcdef"},
        # The same model reasoning is another judge (run 49949083744), and a record from
        # before the level was recorded names none.
        {**_VALIDATED, "judge_reasoning_effort": "high"},
        {k: v for k, v in _VALIDATED.items() if k != "judge_reasoning_effort"},
        # The cosine metric's validations, before 2026-10-24: they name the embedding model
        # its cosine read, or nothing (`eval/gold/v1`), and no grade.
        {**_JUDGE, "embedding_model": "BAAI/bge-m3"},
        _JUDGE,
    ],
)
def test_a_judge_validated_on_another_configuration_is_refused(
    tmp_path: Path, recorded: dict[str, str]
) -> None:
    """A rate describes the judge model and the relevancy grade it was measured on; running
    either changed would score Arabic on a validation of something else."""
    (tmp_path / tier2.AGREEMENT_FILE).write_text(
        json.dumps({"agreement": {"ar": 0.82}, **recorded}), encoding="utf-8"
    )

    with pytest.raises(tier2.JudgeConfigurationChangedError):
        tier2.require_validated_judge(tmp_path, ["ar"], **_JUDGE)
    assert tier2.require_validated_judge(tmp_path, ["en"], **_JUDGE) == {"ar": 0.82}


def test_a_validation_that_names_no_configuration_is_refused(tmp_path: Path) -> None:
    (tmp_path / tier2.AGREEMENT_FILE).write_text(
        json.dumps({"agreement": {"ar": 0.82}}), encoding="utf-8"
    )

    with pytest.raises(tier2.JudgeConfigurationChangedError):
        tier2.require_validated_judge(tmp_path, ["ar"], **_JUDGE)


# ------------------------------------------------------------------ the judge itself ---


class _Metric:
    """A `ragas` metric that scores whatever it is handed, or refuses to."""

    def __init__(
        self,
        value: float | None = 0.8,
        *,
        raises: bool = False,
        failing: frozenset[str] = frozenset(),
    ) -> None:
        self.value = value
        self.raises = raises
        self.failing = failing
        self.calls = 0

    async def ascore(self, **kwargs: object) -> object:
        self.calls += 1
        if self.raises or str(kwargs["user_input"]).removeprefix("How does ") in self.failing:
            raise RuntimeError("the judge could not answer")
        return type("MetricResult", (), {"value": self.value})()


CONTEXTS = ("Mitosis separates the chromosomes.",)

MINIMUMS: dict[str, float] = {tier2.MINIMUM_COVERAGE: 0.9, tier2.MINIMUM_RETRIEVAL: 0.5}
"""The two minimums a Tier-2 run is held to, at values a quality floor test can sit well over."""


def _sample(
    language: str, pair: str = "p1", *, contexts: tuple[str, ...] = CONTEXTS
) -> tier2.Sample:
    return tier2.Sample(
        pair_id=pair,
        language=language,
        question=f"How does {pair}",
        answer="It separates the chromosomes.",
        retrieved_contexts=contexts,
        reference="separates the chromosomes",
    )


async def test_the_judge_reports_each_language_apart() -> None:
    """§29.2's named test at the Tier-2 end: per-language scores, reported separately."""
    report = await tier2.judge(
        [_sample("en"), _sample("ar", "p2")],
        metrics={tier2.FAITHFULNESS: _Metric(0.9)},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.8},
    )

    assert report.per_language["en"].samples == 1
    assert report.per_language["ar"].samples == 1
    assert report.per_language["en"].scores[tier2.FAITHFULNESS] == 0.9


async def test_a_language_with_no_samples_reports_zero_rather_than_nothing() -> None:
    """A missing key would read as "not measured"; a zero sample count reads as "nothing to
    measure", which is the true statement."""
    report = await tier2.judge(
        [_sample("en")],
        metrics={tier2.FAITHFULNESS: _Metric()},
        version="v1",
        judge_model="a-model",
        agreement={},
    )

    assert report.per_language["ar"].samples == 0
    assert report.per_language["ar"].scores == {}


async def test_one_metric_failing_costs_a_sample_not_the_run() -> None:
    """A nightly evaluation that aborted on the first provider hiccup would produce no
    number at all, which is strictly worse than a number over slightly fewer samples — as
    long as the sample count is reported, which it is."""
    report = await tier2.judge(
        [_sample("en"), _sample("ar")],
        metrics={
            tier2.FAITHFULNESS: _Metric(0.9),
            tier2.CONTEXT_RECALL: _Metric(raises=True),
        },
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert report.per_language["en"].scores == {tier2.FAITHFULNESS: 0.9}
    assert report.per_language["en"].samples == 1


async def test_each_metric_is_called_with_the_arguments_its_name_implies() -> None:
    """`ragas`'s collections API is explicit about what each metric reads, and passing a
    uniform bag would mean passing arguments a metric ignores — which is how a metric
    silently scores something other than what its name says."""
    seen: dict[str, set[str]] = {}

    class _Recording(_Metric):
        def __init__(self, name: str) -> None:
            super().__init__(0.5)
            self.name = name

        async def ascore(self, **kwargs: object) -> object:
            seen[self.name] = set(kwargs)
            return await super().ascore(**kwargs)

    await tier2.judge(
        [_sample("en"), _sample("ar")],
        metrics={name: _Recording(name) for name in tier2.METRICS},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert seen[tier2.FAITHFULNESS] == {"user_input", "response", "retrieved_contexts"}
    assert seen[tier2.ANSWER_RELEVANCY] == {"user_input", "response"}
    assert seen[tier2.CONTEXT_PRECISION] == {"user_input", "reference", "retrieved_contexts"}
    assert seen[tier2.CONTEXT_RECALL] == {"user_input", "retrieved_contexts", "reference"}


async def test_the_report_states_what_the_run_cost() -> None:
    """§18.9 Group D. §9.4's `purpose` enum is closed and has no member for evaluation, so
    the spend is reported by the harness rather than tagged into §25.2's per-call stream —
    surfaced here rather than resolved silently."""
    report = await tier2.judge(
        [_sample("en"), _sample("ar")],
        metrics={name: _Metric() for name in tier2.METRICS},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert report.as_json()["judge_calls"] == 2 * len(tier2.METRICS)


async def test_a_tier_two_breach_is_reported_per_language() -> None:
    report = await tier2.judge(
        [_sample("en"), _sample("ar")],
        metrics={tier2.FAITHFULNESS: _Metric(0.3)},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    breaches = report.failures({f"tier2_{tier2.FAITHFULNESS}": 0.6, **MINIMUMS})

    assert len(breaches) == 2


def test_the_judge_is_built_over_eulens_own_client() -> None:
    """A second SDK client would be a second configuration to keep in step, and the one
    that drifted would be the one nobody tested — and this is what puts the judge on the
    endpoint the product actually runs on."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key="x" * 32, base_url="https://inference.invalid/v1")

    metrics = tier2.build_judge(client=client, model="a-model")

    assert set(metrics) == set(tier2.METRICS)


def test_the_judge_reads_no_embedding_model() -> None:
    """Founder decision 2026-10-24: answer relevancy is a graded judgment, so the judge is its
    model alone. An embedder built beside it would be one nothing reads, and its name in the
    record would describe an instrument that does nothing."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key="x" * 32, base_url="https://inference.invalid/v1")

    metrics = tier2.build_judge(client=client, model="a-model")

    assert isinstance(metrics[tier2.ANSWER_RELEVANCY], relevancy.CalibratedAnswerRelevancy)
    assert not any(hasattr(metric, "embeddings") for metric in metrics.values())


def recording_client(bodies: list[dict[str, Any]]) -> Any:
    """An `AsyncOpenAI` whose every request body is kept, answered with an empty claim list."""
    import httpx
    from openai import AsyncOpenAI

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "a-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"claims": []}'},
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return AsyncOpenAI(
        api_key="x" * 32,
        base_url="https://inference.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )


async def test_every_judge_call_is_sent_with_thinking_off() -> None:
    """Run 49949083744: with no level sent the served model reasoned, its reasoning counted
    against `JUDGE_MAX_TOKENS`, and 75 of 106 faithfulness scores were lost to truncation. The
    level is asserted on the wire, where the provider reads it."""
    bodies: list[dict[str, Any]] = []
    metrics = tier2.build_judge(client=recording_client(bodies), model="a-model")

    with contextlib.suppress(Exception):
        await tier2.score_one(tier2.FAITHFULNESS, metrics[tier2.FAITHFULNESS], _sample("en"))

    assert bodies
    assert {body["reasoning_effort"] for body in bodies} == {tier2.JUDGE_REASONING_EFFORT}
    assert {body["max_tokens"] for body in bodies} == {tier2.JUDGE_MAX_TOKENS}
    assert tier2.JUDGE_REASONING_EFFORT == "none"


def test_the_report_names_the_judges_reasoning_level() -> None:
    report = tier2.Report(
        metrics=(tier2.FAITHFULNESS,),
        version="v1",
        at=datetime.now(UTC),
        judge_model="a-model",
        per_language={},
        agreement={},
    )

    assert report.as_json()["judge_reasoning_effort"] == tier2.JUDGE_REASONING_EFFORT


# --------------------------------------------------------------- the dependency line ---


def test_ragas_reaches_no_module_but_the_judge() -> None:
    """§27 excludes the langchain family from the *application*, and `ragas` brings it
    transitively. The exclusion is about what Eulen's request path is built on, so the
    boundary is the judge — asserted against the source tree rather than remembered.

    The judge is `tools.evaluation.tier2`, `tools.evaluation.relevancy` and
    `tools.evaluation.claims`, each importing `ragas` where it needs it; Tier 1 stays the
    zero-inference tier, its evidence audit (`tools.evaluation.evidence`) included. The scan is
    the whole of `eulen/` and carries no exemption, because nothing that ships may reach the
    langchain family at all.
    """
    offenders: list[str] = []
    for path in sorted((REPOSITORY_ROOT / "eulen").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                names = [node.module]
            if any(name.split(".")[0] in {"ragas", "langchain", "langgraph"} for name in names):
                offenders.append(f"{path.name} imports {names}")

    assert not offenders, offenders


class TestMeasuredClient:
    """§32.72's spend measurement, and the `isinstance` contract it has to keep."""

    def _client(self) -> object:
        from openai import AsyncOpenAI

        return AsyncOpenAI(api_key="unused", base_url="https://example.invalid/v1")

    def test_the_judge_is_built_on_an_instance_ragas_will_accept(self) -> None:
        """**A regression test for a bug that made Tier 2 unrunnable.** `ragas` hands the
        client to `instructor`, which rejects anything that is not an `OpenAI` or
        `AsyncOpenAI` by `isinstance` — a forwarding proxy was refused at `llm_factory`
        with "Client must be an instance of one of: OpenAI, AsyncOpenAI", so the judge
        could not be constructed and no Tier-2 run could reach a live provider.
        """
        from openai import AsyncOpenAI

        inner = self._client()

        measured = tier2.MeasuredClient(inner)

        assert measured.client is inner
        assert isinstance(measured.client, AsyncOpenAI)

    async def test_a_completion_is_counted_against_the_run(self) -> None:
        """Instrumenting in place must still measure, or the fix above would have traded
        a broken run for a free one."""
        inner = self._client()
        measured = tier2.MeasuredClient(inner)

        class _Details:
            cached_tokens = 4

        class _Usage:
            prompt_tokens = 10
            completion_tokens = 3
            prompt_tokens_details = _Details()

        class _Response:
            usage = _Usage()

        async def _create(**_: object) -> object:
            return _Response()

        measured.client.chat.completions.create = _create
        # Re-instrumented so the stub sits *under* the accounting, exactly where a real
        # SDK call would.
        measured._instrument(measured.client.chat.completions)

        await measured.client.chat.completions.create()

        assert measured.usage.calls == 1
        assert measured.usage.input_tokens == 6
        assert measured.usage.cached_input_tokens == 4
        assert measured.usage.output_tokens == 3


def test_the_judge_is_given_room_to_answer() -> None:
    """**A regression test for a silent metric.** Faithfulness returns a verdict per claim,
    so its structured output grows with the answer; at the adapter's default ceiling a
    realistic Arabic answer truncated and `instructor` raised `IncompleteOutputException`.
    `score_one` catches that and returns `None`, so the metric vanished from the report
    while the run still looked successful.
    """
    assert tier2.JUDGE_MAX_TOKENS >= 4096


class TestTierTwoGate:
    """§10.13's release gate — the three ways a run is not a pass."""

    def _report(
        self,
        per_language: dict[str, tier2.LanguageScores],
        metrics: tuple[str, ...] = tier2.METRICS,
    ) -> tier2.Report:
        return tier2.Report(
            version="v1",
            at=datetime.now(UTC),
            judge_model="m",
            per_language=per_language,
            metrics=metrics,
        )

    def _floors(self, value: float = 0.5) -> dict[str, float]:
        return {**{f"tier2_{name}": value for name in tier2.METRICS}, **MINIMUMS}

    def test_a_metric_below_its_floor_is_a_breach(self) -> None:
        scores = dict.fromkeys(tier2.METRICS, 0.9)
        scores[tier2.FAITHFULNESS] = 0.4
        report = self._report(
            {
                language: tier2.LanguageScores(
                    samples=10,
                    scores=scores,
                    scored=dict.fromkeys(tier2.METRICS, 10),
                    eligible=dict.fromkeys(tier2.METRICS, 10),
                )
                for language in ("ar", "en")
            }
        )

        breaches = report.failures(self._floors())

        assert any("faithfulness 0.4000 < 0.5000" in breach for breach in breaches)

    def test_a_missing_floor_is_a_breach_rather_than_a_pass(self) -> None:
        """**The defect this replaces.** The manifest carried no `tier2_*` key, every
        lookup returned `None`, and `breaches: []` read as "everything passed" when it
        meant "nothing was checked"."""
        report = self._report(
            {
                language: tier2.LanguageScores(
                    samples=10,
                    scores=dict.fromkeys(tier2.METRICS, 0.9),
                    scored=dict.fromkeys(tier2.METRICS, 10),
                    eligible=dict.fromkeys(tier2.METRICS, 10),
                )
                for language in ("ar", "en")
            }
        )

        breaches = report.failures({})

        # One per metric and language, and one per language for each of the two minimums.
        assert len(breaches) == (len(tier2.METRICS) + 2) * 2
        assert all("no configured tier2_" in breach for breach in breaches)

    def test_a_metric_that_produced_no_score_is_a_breach(self) -> None:
        """A metric that never ran is not a metric that passed — otherwise a gate opens
        precisely when it stops measuring."""
        partial = {name: 0.9 for name in tier2.METRICS if name != tier2.ANSWER_RELEVANCY}
        report = self._report(
            {
                language: tier2.LanguageScores(
                    samples=10,
                    scores=partial,
                    scored=dict.fromkeys(partial, 10),
                    eligible=dict.fromkeys(tier2.METRICS, 10),
                )
                for language in ("ar", "en")
            }
        )

        breaches = report.failures(self._floors())

        assert [b for b in breaches if "answer_relevancy produced no score" in b]

    def test_a_language_with_no_samples_is_a_breach(self) -> None:
        """§22.1 makes the languages equal, so an English-only pass is not a pass."""
        report = self._report(
            {
                "en": tier2.LanguageScores(
                    samples=10,
                    scores=dict.fromkeys(tier2.METRICS, 0.9),
                    scored=dict.fromkeys(tier2.METRICS, 10),
                    eligible=dict.fromkeys(tier2.METRICS, 10),
                ),
                "ar": tier2.LanguageScores(samples=0),
            }
        )

        breaches = report.failures(self._floors())

        assert any("ar has no samples" in breach for breach in breaches)

    def test_a_complete_run_over_its_floors_passes(self) -> None:
        report = self._report(
            {
                language: tier2.LanguageScores(
                    samples=10,
                    scores=dict.fromkeys(tier2.METRICS, 0.9),
                    scored=dict.fromkeys(tier2.METRICS, 10),
                    eligible=dict.fromkeys(tier2.METRICS, 10),
                )
                for language in ("ar", "en")
            }
        )

        assert report.failures(self._floors()) == ()


def test_a_mean_is_reported_beside_the_count_it_was_taken_over() -> None:
    """**A regression test for a misleading denominator.** The report printed
    `samples: 106` beside a mean computed over 67, because `ragas` refuses a sample whose
    `retrieved_contexts` is empty and `score_one` returns `None` for it."""
    scores = tier2.LanguageScores(
        samples=106, scores={tier2.FAITHFULNESS: 0.75}, scored={tier2.FAITHFULNESS: 67}
    )

    rendered = scores.as_json()

    assert rendered["samples"] == 106
    assert rendered["scored"] == {tier2.FAITHFULNESS: 67}
    assert rendered["unscored"] == {tier2.FAITHFULNESS: 39}


# ------------------------------------------------- coverage: what a score was taken over ---

FLOORS: dict[str, float] = {**{f"tier2_{name}": 0.5 for name in tier2.METRICS}, **MINIMUMS}
"""Every floor the gate reads, low enough that only coverage or retrieval can fail."""


def _population(language: str, count: int, *, empty: int = 0) -> list[tier2.Sample]:
    """`count` answered questions, the first `empty` of which retrieved nothing."""
    return [
        _sample(language, f"{language}-{number}", contexts=() if number < empty else CONTEXTS)
        for number in range(count)
    ]


def _failing(*, every: int, count: int = 100) -> frozenset[str]:
    """The pairs, in both languages, a judge fails on: all but one in every `every`."""
    return frozenset(
        f"{language}-{number}"
        for language in ("ar", "en")
        for number in range(count)
        if number % every
    )


async def _judged(
    samples: list[tier2.Sample], *, failing: frozenset[str] = frozenset()
) -> tier2.Report:
    return await tier2.judge(
        samples,
        metrics={name: _Metric(0.95, failing=failing) for name in tier2.METRICS},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )


async def test_a_run_that_lost_nine_measurements_in_ten_is_a_breach() -> None:
    """**The reproduced defect.** Ten samples in a hundred scored, per language and metric, and
    the surviving mean sat over every floor, so the gate passed on a tenth of its evidence."""
    report = await _judged(
        [*_population("en", 100), *_population("ar", 100)], failing=_failing(every=10)
    )

    assert report.failures(FLOORS) == tuple(
        f"{language}.{metric} scored 10 of 100 eligible samples (0.1000) < 0.9000 minimum coverage"
        for language in ("ar", "en")
        for metric in sorted(tier2.METRICS)
    )


async def test_failures_up_to_the_minimum_are_tolerated_and_one_more_is_not() -> None:
    """The per-sample tolerance is intentional (`score_one`), so the gate is the minimum and
    not zero: exactly nine in ten scored passes, eighty-nine in a hundred does not."""
    samples = [*_population("en", 100), *_population("ar", 100)]
    tolerated = frozenset(
        f"{language}-{number}" for language in ("ar", "en") for number in range(0, 100, 10)
    )

    assert (await _judged(samples, failing=tolerated)).failures(FLOORS) == ()

    one_more = tolerated | {"en-1"}
    breaches = (await _judged(samples, failing=one_more)).failures(FLOORS)

    assert breaches == tuple(
        f"en.{metric} scored 89 of 100 eligible samples (0.8900) < 0.9000 minimum coverage"
        for metric in sorted(tier2.METRICS)
    )


async def test_total_scoring_loss_is_a_breach_and_is_visible_in_the_report() -> None:
    """A metric nothing scored used to vanish from `scored` and `unscored` altogether, so the
    report showed no trace of the loss the breach names."""
    report = await _judged(
        [*_population("en", 20), *_population("ar", 20)],
        failing=frozenset(f"{language}-{n}" for language in ("ar", "en") for n in range(20)),
    )

    assert report.failures(FLOORS) == tuple(
        f"{language}.{metric} produced no score"
        for language in ("ar", "en")
        for metric in sorted(tier2.METRICS)
    )
    english = report.as_json()["per_language"]["en"]  # type: ignore[index]
    for metric in tier2.METRICS:
        assert english["eligible"][metric] == 20
        assert english["scored"][metric] == 0
        assert english["unscored"][metric] == 20
        assert metric not in english


def test_each_language_and_metric_is_held_to_the_minimum_on_its_own() -> None:
    """§22.1: neither language carries the other, and one metric's coverage does not carry
    another's. One cell short is one breach, whatever the rest of the grid looks like."""
    full = dict.fromkeys(tier2.METRICS, 100)
    scores = dict.fromkeys(tier2.METRICS, 0.9)
    report = tier2.Report(
        version="v1",
        at=datetime.now(UTC),
        judge_model="m",
        per_language={
            "en": tier2.LanguageScores(
                samples=100,
                scores=scores,
                eligible=full,
                scored={**full, tier2.CONTEXT_RECALL: 85},
            ),
            "ar": tier2.LanguageScores(
                samples=100,
                scores=scores,
                eligible=full,
                scored={**full, tier2.FAITHFULNESS: 50},
            ),
        },
    )

    assert report.failures(FLOORS) == (
        "ar.faithfulness scored 50 of 100 eligible samples (0.5000) < 0.9000 minimum coverage",
        "en.context_recall scored 85 of 100 eligible samples (0.8500) < 0.9000 minimum coverage",
    )


async def test_a_turn_that_retrieved_nothing_is_not_a_judge_failure() -> None:
    """Coverage is taken over the samples a metric can be asked about. A turn with no retrieved
    passages is refused by `ragas` for the three context metrics before any judge call, and
    holding the provider to that would block the run the calibration record shows is healthy
    (77% of English offered samples are scoreable on the three context metrics)."""
    metrics = {name: _Metric(0.95) for name in tier2.METRICS}

    report = await tier2.judge(
        [*_population("en", 100, empty=30), *_population("ar", 100, empty=30)],
        metrics=metrics,
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    english = report.per_language["en"]
    assert english.eligible == {
        tier2.ANSWER_RELEVANCY: 100,
        tier2.FAITHFULNESS: 70,
        tier2.CONTEXT_PRECISION: 70,
        tier2.CONTEXT_RECALL: 70,
    }
    assert english.scored == english.eligible
    assert report.failures(FLOORS) == ()
    # Never asked, rather than asked and refused: no call, no warning, no spend.
    assert metrics[tier2.FAITHFULNESS].calls == 140
    assert metrics[tier2.ANSWER_RELEVANCY].calls == 200


async def test_failures_among_eligible_samples_still_count_when_some_are_ineligible() -> None:
    """Excluding what could never be scored must not forgive what could and was not."""
    failing = frozenset(f"en-{number}" for number in range(30, 38))

    report = await _judged(
        [*_population("en", 100, empty=30), *_population("ar", 100)], failing=failing
    )

    # Answer relevancy reads no passages, so every English sample is eligible for it and
    # eight failures in a hundred stay inside the minimum.
    assert report.failures(FLOORS) == tuple(
        f"en.{metric} scored 62 of 70 eligible samples (0.8857) < 0.9000 minimum coverage"
        for metric in sorted(tier2.CONTEXT_METRICS)
    )


async def test_a_language_whose_every_turn_retrieved_nothing_has_no_context_score() -> None:
    report = await _judged([*_population("en", 10, empty=10), *_population("ar", 10)])

    assert report.failures(FLOORS) == (
        "en retrieved passages for 0 of 10 samples (0.0000) < 0.5000 minimum retrieval",
        *(
            f"en.{metric} produced no score"
            for metric in sorted(tier2.METRICS)
            if metric != tier2.ANSWER_RELEVANCY
        ),
    )


async def test_a_quality_breach_and_a_coverage_breach_are_both_reported() -> None:
    """Coverage is additional to the existing floors, which are unchanged."""
    failing = frozenset(f"{language}-{n}" for language in ("ar", "en") for n in range(50))
    report = await tier2.judge(
        [*_population("en", 100), *_population("ar", 100)],
        metrics={tier2.FAITHFULNESS: _Metric(0.3, failing=failing)},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert report.failures({"tier2_faithfulness": 0.6, **MINIMUMS}) == (
        "ar.faithfulness 0.3000 < 0.6000",
        "ar.faithfulness scored 50 of 100 eligible samples (0.5000) < 0.9000 minimum coverage",
        "en.faithfulness 0.3000 < 0.6000",
        "en.faithfulness scored 50 of 100 eligible samples (0.5000) < 0.9000 minimum coverage",
    )


def _complete(samples: int = 10) -> tier2.Report:
    return tier2.Report(
        version="v1",
        at=datetime.now(UTC),
        judge_model="m",
        per_language={
            language: tier2.LanguageScores(
                samples=samples,
                scores=dict.fromkeys(tier2.METRICS, 0.9),
                eligible=dict.fromkeys(tier2.METRICS, samples),
                scored=dict.fromkeys(tier2.METRICS, samples),
            )
            for language in ("ar", "en")
        },
    )


def test_a_missing_minimum_is_a_breach_rather_than_a_pass() -> None:
    """The same defect as a missing quality floor: an absent key reading as "nothing to check"."""
    floors = {f"tier2_{name}": 0.5 for name in tier2.METRICS}

    assert _complete().failures(floors) == (
        f"ar has no configured {tier2.MINIMUM_COVERAGE} minimum",
        f"ar has no configured {tier2.MINIMUM_RETRIEVAL} minimum",
        f"en has no configured {tier2.MINIMUM_COVERAGE} minimum",
        f"en has no configured {tier2.MINIMUM_RETRIEVAL} minimum",
    )


@pytest.mark.parametrize("key", [tier2.MINIMUM_COVERAGE, tier2.MINIMUM_RETRIEVAL])
@pytest.mark.parametrize("minimum", [0.0, -0.1, 1.01, float("nan"), float("inf")])
def test_a_minimum_that_is_not_a_fraction_is_a_breach(key: str, minimum: float) -> None:
    """A zero, a negative or a NaN would switch the gate off while the key sat in the manifest."""
    floors = {**FLOORS, key: minimum}

    breaches = _complete().failures(floors)

    assert len(breaches) == 2
    assert all(
        breach.endswith(f"{key} {minimum!r} is not a fraction in (0, 1]") for breach in breaches
    )


def test_a_minimum_of_one_demands_every_eligible_sample() -> None:
    report = _complete(10)
    scored = dict.fromkeys(tier2.METRICS, 10)
    scored[tier2.FAITHFULNESS] = 9
    short = tier2.Report(
        version="v1",
        at=report.at,
        judge_model="m",
        per_language={
            **report.per_language,
            "en": tier2.LanguageScores(
                samples=10,
                scores=dict.fromkeys(tier2.METRICS, 0.9),
                eligible=dict.fromkeys(tier2.METRICS, 10),
                scored=scored,
            ),
        },
    )
    floors = {**FLOORS, tier2.MINIMUM_COVERAGE: 1.0}

    assert report.failures(floors) == ()
    assert short.failures(floors) == (
        "en.faithfulness scored 9 of 10 eligible samples (0.9000) < 1.0000 minimum coverage",
    )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_a_non_finite_score_is_not_a_score(value: float) -> None:
    """`ragas` returns NaN from `Faithfulness` when it extracts no statements. A NaN mean
    compares false against every floor, so it passed the gate while printing as bare `NaN`
    in a report no JSON parser reads."""
    assert await tier2.score_one(tier2.FAITHFULNESS, _Metric(value), _sample("en")) is None


async def test_a_metric_that_only_returned_nan_is_a_breach_and_the_report_is_strict_json() -> None:
    report = await tier2.judge(
        [*_population("en", 10), *_population("ar", 10)],
        metrics={name: _Metric(float("nan")) for name in tier2.METRICS},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert report.failures(FLOORS) == tuple(
        f"{language}.{metric} produced no score"
        for language in ("ar", "en")
        for metric in sorted(tier2.METRICS)
    )
    json.dumps(report.as_json(), allow_nan=False)


async def test_an_isolated_nan_costs_one_sample_and_not_the_mean() -> None:
    class _Once(_Metric):
        async def ascore(self, **kwargs: object) -> object:
            self.value = float("nan") if kwargs["user_input"] == "How does en-0" else 0.8
            return await super().ascore(**kwargs)

    report = await tier2.judge(
        [*_population("en", 10), *_population("ar", 10)],
        metrics={tier2.FAITHFULNESS: _Once()},
        version="v1",
        judge_model="a-model",
        agreement={"ar": 0.9},
    )

    assert report.per_language["en"].scores == {tier2.FAITHFULNESS: pytest.approx(0.8)}
    assert report.per_language["en"].scored == {tier2.FAITHFULNESS: 9}
    assert report.failures({"tier2_faithfulness": 0.5, **MINIMUMS}) == ()


async def test_the_report_counts_agree_with_each_other() -> None:
    """Eligible, scored and unscored are one partition, and the judge-call figure is the number
    of metric evaluations actually asked for."""
    failing = frozenset(f"en-{number}" for number in range(30, 35))
    report = await _judged(
        [*_population("en", 50, empty=30), *_population("ar", 40)], failing=failing
    )

    rendered = report.as_json()
    per_language = rendered["per_language"]
    assert isinstance(per_language, dict)
    asked = 0
    for language, expected in (("en", 50), ("ar", 40)):
        counts = per_language[language]
        assert counts["samples"] == expected
        assert counts["retrieved"] == counts["eligible"][tier2.FAITHFULNESS]
        for metric in tier2.METRICS:
            assert (
                counts["eligible"][metric] == counts["scored"][metric] + counts["unscored"][metric]
            )
            asked += counts["eligible"][metric]
    assert rendered["judge_calls"] == asked == 50 + 3 * 20 + 40 * 4
    assert per_language["en"]["unscored"] == {
        tier2.ANSWER_RELEVANCY: 5,
        tier2.CONTEXT_PRECISION: 5,
        tier2.CONTEXT_RECALL: 5,
        tier2.FAITHFULNESS: 5,
    }


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_every_committed_set_carries_the_coverage_minimum(version: str) -> None:
    """Founder decision, 2026-10-19: 0.90 of the eligible samples, per language and metric,
    held beside the other Tier-2 floors so lowering it is a visible edit to a data file."""
    manifest = gold_set.load(REPOSITORY_ROOT / "eval" / "gold" / version).manifest

    assert manifest.thresholds[tier2.MINIMUM_COVERAGE] == 0.9


# ----------------------------------------- retrieval: how many turns had anything to judge ---


async def test_most_turns_retrieving_nothing_is_a_breach_though_every_score_passes() -> None:
    """**The hole coverage leaves.** Ninety of a hundred English turns retrieved nothing, so the
    three context metrics were asked about ten, scored all ten, and their mean sat over every
    floor. Coverage is a share of what could be asked and reads 1.0; this is the share of what
    was offered."""
    report = await _judged([*_population("en", 100, empty=90), *_population("ar", 100)])

    english = report.per_language["en"]
    assert english.scored[tier2.FAITHFULNESS] == english.eligible[tier2.FAITHFULNESS] == 10
    assert english.scores[tier2.FAITHFULNESS] == pytest.approx(0.95)
    assert report.failures(FLOORS) == (
        "en retrieved passages for 10 of 100 samples (0.1000) < 0.5000 minimum retrieval",
    )


async def test_a_turn_that_retrieved_nothing_still_counts_against_answer_relevancy_only() -> None:
    """The breach is one per language, not one per metric: answer relevancy reads no passages,
    so every empty turn is still asked about and scored on it."""
    report = await _judged([*_population("en", 100, empty=90), *_population("ar", 100)])

    english = report.per_language["en"]
    assert english.eligible[tier2.ANSWER_RELEVANCY] == english.scored[tier2.ANSWER_RELEVANCY] == 100
    assert len(report.failures(FLOORS)) == 1


async def test_retrieval_at_the_minimum_passes_and_one_turn_fewer_does_not() -> None:
    at_minimum = await _judged([*_population("en", 100, empty=50), *_population("ar", 100)])
    below = await _judged([*_population("en", 100, empty=51), *_population("ar", 100)])

    assert at_minimum.failures(FLOORS) == ()
    assert below.failures(FLOORS) == (
        "en retrieved passages for 49 of 100 samples (0.4900) < 0.5000 minimum retrieval",
    )


async def test_each_language_is_held_to_the_retrieval_minimum_on_its_own() -> None:
    """§22.1: a language that retrieves well does not carry one that does not."""
    only_arabic = await _judged([*_population("en", 100), *_population("ar", 100, empty=80)])
    both = await _judged([*_population("en", 100, empty=80), *_population("ar", 100, empty=80)])

    assert only_arabic.failures(FLOORS) == (
        "ar retrieved passages for 20 of 100 samples (0.2000) < 0.5000 minimum retrieval",
    )
    assert both.failures(FLOORS) == (
        "ar retrieved passages for 20 of 100 samples (0.2000) < 0.5000 minimum retrieval",
        "en retrieved passages for 20 of 100 samples (0.2000) < 0.5000 minimum retrieval",
    )


async def test_a_minimum_retrieval_of_one_demands_every_turn_retrieved() -> None:
    report = await _judged([*_population("en", 10, empty=1), *_population("ar", 10)])

    assert report.failures({**FLOORS, tier2.MINIMUM_RETRIEVAL: 1.0}) == (
        "en retrieved passages for 9 of 10 samples (0.9000) < 1.0000 minimum retrieval",
    )
    assert report.failures({**FLOORS, tier2.MINIMUM_RETRIEVAL: 0.9}) == ()


async def test_retrieval_and_coverage_breaches_are_reported_together_ahead_of_the_metrics() -> None:
    """A judge that failed on top of a pipeline that retrieved nothing is two findings."""
    failing = frozenset(f"en-{number}" for number in range(90, 100))
    report = await _judged(
        [*_population("en", 100, empty=90), *_population("ar", 100)], failing=failing
    )

    assert report.failures({**FLOORS, tier2.MINIMUM_COVERAGE: 0.95}) == (
        "en retrieved passages for 10 of 100 samples (0.1000) < 0.5000 minimum retrieval",
        "en.answer_relevancy scored 90 of 100 eligible samples (0.9000) < 0.9500 minimum coverage",
        "en.context_precision produced no score",
        "en.context_recall produced no score",
        "en.faithfulness produced no score",
    )


def test_a_report_that_does_not_say_how_many_turns_retrieved_is_a_breach() -> None:
    """No fallback to "all of them": a count a report omits cannot excuse a shortfall. Hand-built
    reports and any future deserialised one are the only way to meet this, since `judge` records
    the counts for every metric it was configured with."""
    unrecorded = tier2.LanguageScores(
        samples=10,
        scores=dict.fromkeys(tier2.METRICS, 0.9),
        scored=dict.fromkeys(tier2.METRICS, 10),
    )
    no_context_metric = tier2.LanguageScores(
        samples=10,
        scores={tier2.ANSWER_RELEVANCY: 0.9},
        scored={tier2.ANSWER_RELEVANCY: 10},
        eligible={tier2.ANSWER_RELEVANCY: 10},
    )

    for scores, metrics in (
        (unrecorded, tier2.METRICS),
        (no_context_metric, (tier2.ANSWER_RELEVANCY,)),
    ):
        report = tier2.Report(
            version="v1",
            at=datetime.now(UTC),
            judge_model="m",
            per_language={"en": scores, "ar": scores},
            metrics=metrics,
        )
        assert report.failures(FLOORS) == (
            "ar does not say how many samples retrieved a passage",
            "en does not say how many samples retrieved a passage",
        )
        assert "retrieved" not in scores.as_json()


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_every_committed_set_carries_the_retrieval_minimum(version: str) -> None:
    """Founder decision, 2026-10-20: held beside the other Tier-2 floors, per language."""
    manifest = gold_set.load(REPOSITORY_ROOT / "eval" / "gold" / version).manifest

    assert 0.0 < manifest.thresholds[tier2.MINIMUM_RETRIEVAL] <= 1.0
