"""§32.45's Arabic judge validation — the parts that decide the published rate.

**The provider round trip is not exercised here** and cannot be: `emit` drives the real
judge, which is what `OPERATIONS.md` has a founder run by hand. What is asserted is
everything the rate actually depends on once the scores exist — the banding, the sampling,
and the arithmetic — because those are what make a published agreement reproducible by
someone who does not trust it.

**The statistic is asserted against hand-computed numbers**, not against whatever the
implementation happens to return. A test that recomputed the result the same way would
confirm only that the code is self-consistent.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from eulen.accounts.events.activity import Activity
from tests.conftest import REPOSITORY_ROOT
from tools import economics_calibration, judge_validation
from tools.evaluation import relevancy, tier2


def _sample(pair_id: str) -> tier2.Sample:
    return tier2.Sample(
        pair_id=pair_id,
        language="ar",
        question="س",
        answer="ج",
        retrieved_contexts=("م",),
        reference="ر",
    )


class TestBanding:
    def test_the_three_bands_split_the_unit_scale_at_thirds(self) -> None:
        assert judge_validation.band(0.0) == 0
        assert judge_validation.band(0.33) == 0
        assert judge_validation.band(1 / 3) == 1
        assert judge_validation.band(0.66) == 1
        assert judge_validation.band(2 / 3) == 2
        assert judge_validation.band(1.0) == 2

    def test_scores_either_side_of_a_cut_point_do_not_agree(self) -> None:
        """The banding is what makes 'seven in ten' countable, so a pair that straddles a
        cut point must be a miss — otherwise the statistic is a tolerance window wearing a
        band's name."""
        assert judge_validation.band(0.32) != judge_validation.band(0.34)


class TestDraw:
    def test_a_sample_smaller_than_the_set_is_evenly_spaced(self) -> None:
        samples = tuple(_sample(f"ar-{index:03d}") for index in range(10))

        drawn = judge_validation.draw(samples, 5)

        assert [entry.pair_id for entry in drawn] == [
            "ar-000",
            "ar-002",
            "ar-004",
            "ar-006",
            "ar-008",
        ]

    def test_the_draw_is_deterministic(self) -> None:
        """Reproducible from the same `answers.jsonl`, with no seed to mislay — a sample
        nobody can redraw is a rate nobody can check."""
        samples = tuple(_sample(f"ar-{index:03d}") for index in range(30))

        assert judge_validation.draw(samples, 7) == judge_validation.draw(samples, 7)

    def test_asking_for_more_than_exists_returns_the_whole_set(self) -> None:
        samples = tuple(_sample(f"ar-{index:03d}") for index in range(3))

        assert judge_validation.draw(samples, 40) == samples


def _scores(rows: list[tuple[str, str, float]]) -> list[dict[str, Any]]:
    return [{"pair_id": pair, "metric": metric, "value": value} for pair, metric, value in rows]


class TestCompare:
    def test_agreement_counts_judgments_in_the_same_band(self) -> None:
        """Three of four judgments share a band, so the rate is 0.75 — computed by hand."""
        judge = _scores(
            [
                ("a", "faithfulness", 0.9),
                ("a", "context_recall", 0.1),
                ("b", "faithfulness", 0.5),
                ("b", "context_recall", 0.9),
            ]
        )
        evaluator = _scores(
            [
                ("a", "faithfulness", 1.0),
                ("a", "context_recall", 0.2),
                ("b", "faithfulness", 0.4),
                ("b", "context_recall", 0.1),
            ]
        )

        result = judge_validation.compare(judge, evaluator)

        assert result["judgments"] == 4
        assert result["matches"] == 3
        assert result["agreement"] == 0.75

    def test_only_judgments_both_sides_scored_are_counted(self) -> None:
        """A metric the judge could not answer is not a disagreement — `score_one` returns
        `None` on a provider failure, and counting the gap as a miss would make an outage
        look like a miscalibrated judge."""
        judge = _scores([("a", "faithfulness", 0.9), ("a", "context_recall", 0.9)])
        evaluator = _scores([("a", "faithfulness", 0.9)])

        result = judge_validation.compare(judge, evaluator)

        assert result["judgments"] == 1
        assert result["agreement"] == 1.0
        assert result["judge_only"] == ["a:context_recall"]

    def test_a_metric_with_no_variance_is_flagged(self) -> None:
        """Perfect agreement about a constant is agreement about nothing, and a headline
        carried by one such metric has to be visible rather than averaged away."""
        judge = _scores([("a", "context_recall", 0.0), ("b", "context_recall", 0.0)])
        evaluator = _scores([("a", "context_recall", 0.0), ("b", "context_recall", 0.0)])

        result = judge_validation.compare(judge, evaluator)

        assert result["agreement"] == 1.0
        assert result["per_metric"]["context_recall"]["degenerate"] is True

    def test_a_metric_that_is_nearly_constant_is_also_flagged(self) -> None:
        """Two distinct values is not a scale. Thirty-nine identical answers and one
        exception carries no information about whether a judge reads Arabic, and a
        breakdown that called it healthy would let it prop up the headline unnoticed."""
        rows = [(f"p{index}", "context_recall", 1.0) for index in range(19)]
        rows.append(("p19", "context_recall", 0.0))

        result = judge_validation.compare(_scores(rows), _scores(rows))

        assert result["per_metric"]["context_recall"]["judge_concentration"] == 0.95
        assert result["per_metric"]["context_recall"]["degenerate"] is True

    def test_a_metric_that_actually_discriminates_is_not_flagged(self) -> None:
        rows = [(f"p{index}", "faithfulness", index / 10) for index in range(10)]

        result = judge_validation.compare(_scores(rows), _scores(rows))

        assert result["per_metric"]["faithfulness"]["degenerate"] is False

    def test_per_metric_agreement_is_reported_beside_the_headline(self) -> None:
        judge = _scores([("a", "faithfulness", 0.9), ("a", "context_recall", 0.9)])
        evaluator = _scores([("a", "faithfulness", 0.9), ("a", "context_recall", 0.1)])

        result = judge_validation.compare(judge, evaluator)

        assert result["per_metric"]["faithfulness"]["agreement"] == 1.0
        assert result["per_metric"]["context_recall"]["agreement"] == 0.0
        assert result["per_metric"]["context_recall"]["mean_absolute_difference"] == 0.8


class TestAgree:
    def _write(self, directory: Path, judge: list[Any], evaluator: list[Any]) -> Path:
        target = directory / judge_validation.VALIDATION_DIR
        target.mkdir(parents=True, exist_ok=True)
        (target / judge_validation.JUDGE_SCORES).write_text(
            json.dumps(
                {
                    "judge_model": "m",
                    "judge_reasoning_effort": "none",
                    "relevancy_instrument": "i",
                    "samples": ["a", "b"],
                    "scores": judge,
                }
            ),
            encoding="utf-8",
        )
        (target / judge_validation.EVALUATOR_SCORES).write_text(
            json.dumps({"evaluator": "e", "scored_at": "2026-09-08", "scores": evaluator}),
            encoding="utf-8",
        )
        return target

    def test_a_rate_at_or_above_the_floor_writes_the_gate_file(self, tmp_path: Path) -> None:
        rows = [("a", "faithfulness", 0.9), ("b", "faithfulness", 0.1)]
        self._write(tmp_path, _scores(rows), _scores(rows))

        status, payload = judge_validation.agree(tmp_path, write=True)

        assert status == judge_validation.EXIT_OK
        assert payload["meets_floor"] is True
        written = json.loads((tmp_path / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert written["agreement"]["ar"] == 1.0
        assert written["evaluator"] == "e"
        assert tier2.read_validated_configuration(tmp_path) == {
            "judge_model": "m",
            "judge_reasoning_effort": "none",
            "relevancy_instrument": "i",
        }

    def test_the_gate_file_publishes_a_metric_that_fell_below_the_floor(
        self, tmp_path: Path
    ) -> None:
        """A headline can pass while one metric carries almost none of it. Publishing the
        per-metric breakdown beside the rate is what stops that being discoverable only by
        someone who went looking in the evidence directory."""
        agreeing = [(f"p{index}", "faithfulness", 0.9) for index in range(4)]
        judge = _scores([*agreeing, ("p0", "answer_relevancy", 0.9)])
        evaluator = _scores([*agreeing, ("p0", "answer_relevancy", 0.1)])
        self._write(tmp_path, judge, evaluator)

        judge_validation.agree(tmp_path, write=True)

        written = json.loads((tmp_path / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert written["per_metric_agreement"]["faithfulness"] == 1.0
        assert written["per_metric_agreement"]["answer_relevancy"] == 0.0
        assert written["below_floor_metrics"] == ["answer_relevancy"]

    def test_the_file_tier_two_reads_is_the_file_this_writes(self, tmp_path: Path) -> None:
        """The gate's own reader is what proves the shape, rather than a second opinion
        about what the shape should be."""
        rows = [("a", "faithfulness", 0.9), ("b", "faithfulness", 0.1)]
        self._write(tmp_path, _scores(rows), _scores(rows))

        judge_validation.agree(tmp_path, write=True)

        assert tier2.read_agreement(tmp_path) == {"ar": 1.0}

    def test_a_rate_below_the_floor_writes_nothing_and_exits_non_zero(self, tmp_path: Path) -> None:
        """§32.45's obligation is not satisfied by a number that missed, and a gate file
        written anyway would make the refusal unreachable for the wrong reason."""
        judge = _scores([("a", "faithfulness", 0.9), ("b", "faithfulness", 0.9)])
        evaluator = _scores([("a", "faithfulness", 0.1), ("b", "faithfulness", 0.1)])
        self._write(tmp_path, judge, evaluator)

        status, payload = judge_validation.agree(tmp_path, write=True)

        assert status == judge_validation.EXIT_BELOW_FLOOR
        assert payload["meets_floor"] is False
        assert not (tmp_path / tier2.AGREEMENT_FILE).exists()

    def test_the_evidence_is_recorded_whether_or_not_the_floor_is_met(self, tmp_path: Path) -> None:
        """A measurement that missed is still a measurement, and the run that produced it
        has to stay auditable — otherwise the only preserved evidence is evidence that
        passed."""
        judge = _scores([("a", "faithfulness", 0.9)])
        evaluator = _scores([("a", "faithfulness", 0.1)])
        target = self._write(tmp_path, judge, evaluator)

        judge_validation.agree(tmp_path, write=True)

        evidence = json.loads(
            (target / judge_validation.AGREEMENT_EVIDENCE).read_text(encoding="utf-8")
        )
        assert evidence["agreement"] == 0.0
        assert evidence["minimum_agreement"] == tier2.MINIMUM_AGREEMENT

    def test_no_write_records_the_evidence_without_opening_the_gate(self, tmp_path: Path) -> None:
        rows = [("a", "faithfulness", 0.9)]
        self._write(tmp_path, _scores(rows), _scores(rows))

        status, _ = judge_validation.agree(tmp_path, write=False)

        assert status == judge_validation.EXIT_OK
        assert not (tmp_path / tier2.AGREEMENT_FILE).exists()

    def test_a_missing_evaluator_file_is_unrunnable_rather_than_a_failure(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / judge_validation.VALIDATION_DIR
        target.mkdir(parents=True)
        (target / judge_validation.JUDGE_SCORES).write_text(
            json.dumps({"scores": []}), encoding="utf-8"
        )

        status, payload = judge_validation.agree(tmp_path, write=True)

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert judge_validation.EVALUATOR_SCORES in str(payload["error"])


class TestRatedSample:
    def _write(self, directory: Path, pair_ids: list[str]) -> None:
        target = directory / judge_validation.VALIDATION_DIR
        target.mkdir(parents=True, exist_ok=True)
        (target / judge_validation.EVALUATOR_SCORES).write_text(
            json.dumps(
                {"scores": [{"pair_id": p, "metric": "faithfulness", "value": 1} for p in pair_ids]}
            ),
            encoding="utf-8",
        )

    def _samples(self, pair_ids: list[str]) -> tuple[tier2.Sample, ...]:
        return tuple(
            tier2.Sample(
                pair_id=p,
                language="ar",
                question="q",
                answer="a",
                retrieved_contexts=("c",),
                reference="r",
            )
            for p in pair_ids
        )

    def test_a_re_validation_scores_exactly_what_the_rater_scored(self, tmp_path: Path) -> None:
        """Not a fresh draw: the set changed since the rater scored, so a draw would differ."""
        self._write(tmp_path, ["ar-1", "ar-4"])
        samples = self._samples(["ar-1", "ar-2", "ar-3", "ar-4"])

        rated = judge_validation.rated_sample(tmp_path, samples)

        assert rated is not None
        assert [sample.pair_id for sample in rated] == ["ar-1", "ar-4"]

    def test_with_no_rater_yet_the_sample_is_drawn(self, tmp_path: Path) -> None:
        assert judge_validation.rated_sample(tmp_path, self._samples(["ar-1"])) is None

    def test_a_rated_sample_the_set_lost_is_refused(self, tmp_path: Path) -> None:
        self._write(tmp_path, ["ar-1", "ar-9"])

        with pytest.raises(ValueError, match="ar-9"):
            judge_validation.rated_sample(tmp_path, self._samples(["ar-1"]))


class TestPopulationFloor:
    def test_the_floor_is_the_margin_beneath_the_worse_language(self) -> None:
        """The rule `manifest.json` states, on the two populations it was set from."""
        assert judge_validation.population_floor({"ar": 0.661, "en": 0.5624}) == 0.46
        assert judge_validation.population_floor({"ar": 0.5376, "en": 0.522}) == 0.42

    def test_the_floor_rounds_down_rather_than_nearer_the_mean(self) -> None:
        assert judge_validation.population_floor({"ar": 0.70, "en": 0.5799}) == 0.47
        assert judge_validation.population_floor({"ar": 0.70, "en": 0.58}) == 0.48

    def test_each_judge_model_s_population_has_its_own_file(self, tmp_path: Path) -> None:
        first = judge_validation.population_file(tmp_path, "deepseek-ai/DeepSeek-V4-Flash-0731")
        second = judge_validation.population_file(tmp_path, "another/judge")
        assert first != second
        assert first.name == "population-deepseek-ai--DeepSeek-V4-Flash-0731.json"


class TestLoadSamples:
    def _answers(self, directory: Path, rows: list[dict[str, Any]]) -> None:
        (directory / "answers.jsonl").write_text(
            "".join(json.dumps(row, ensure_ascii=False) + chr(10) for row in rows),
            encoding="utf-8",
        )

    def _row(self, pair_id: str, language: str, contexts: list[str]) -> dict[str, Any]:
        return {
            "pair_id": pair_id,
            "language": language,
            "question": "q",
            "answer": "a",
            "retrieved_contexts": contexts,
            "reference": "r",
        }

    def test_english_rows_are_not_scored(self, tmp_path: Path) -> None:
        """§32.45's obligation is about Arabic, and `require_validated_judge` exempts
        English because the judge is published in the language it was tuned on."""
        self._answers(
            tmp_path,
            [self._row("en-1", "en", ["c"]), self._row("ar-1", "ar", ["c"])],
        )

        assert [s.pair_id for s in judge_validation.load_samples(tmp_path)] == ["ar-1"]

    def test_the_population_reads_every_answer_in_both_languages(self, tmp_path: Path) -> None:
        """Relevancy needs no retrieved context, so its population is every answer."""
        self._answers(
            tmp_path,
            [self._row("en-1", "en", []), self._row("ar-1", "ar", ["c"])],
        )

        drawn = judge_validation.load_samples(tmp_path, grounded_only=False, language=None)
        assert [s.pair_id for s in drawn] == ["ar-1", "en-1"]

    def test_turns_that_retrieved_nothing_are_excluded(self, tmp_path: Path) -> None:
        """Three of the four metrics ask about the retrieved contexts, so a turn with none
        cannot separate a calibrated judge from a miscalibrated one — and zeros that agree
        trivially would raise the published rate while measuring nothing."""
        self._answers(
            tmp_path,
            [self._row("ar-1", "ar", []), self._row("ar-2", "ar", ["c"])],
        )

        assert [s.pair_id for s in judge_validation.load_samples(tmp_path)] == ["ar-2"]

    def test_the_unfiltered_count_stays_available_for_the_report(self, tmp_path: Path) -> None:
        """A validation measured over half the set has to be able to say so."""
        self._answers(
            tmp_path,
            [self._row("ar-1", "ar", []), self._row("ar-2", "ar", ["c"])],
        )

        every = judge_validation.load_samples(tmp_path, grounded_only=False)

        assert [s.pair_id for s in every] == ["ar-1", "ar-2"]


class TestSpendReachesTheLedger:
    """§32.72 — the validation runs the judge, so its tokens are the judge's activity.

    **The gap this pins.** `emit` drives 618 real provider calls in the published run and
    measured every one of them, but the figure went only into `judge_scores.json`. A number in
    an evaluation report is not §18.9's register: `activity_totals` cannot see it, so
    `retrieval_eval_tier2` was understated by the whole cost of every validation ever run.
    """

    def _wire(
        self, monkeypatch: Any, tmp_path: Path, *, raises: bool = False
    ) -> list[tuple[str, tier2.JudgeUsage]]:
        """Stand in for the provider, the judge and the recorder; keep the real `emit`."""
        (tmp_path / "answers.jsonl").write_text(
            json.dumps(
                {
                    "pair_id": "ar-1",
                    "language": "ar",
                    "question": "q",
                    "answer": "a",
                    "retrieved_contexts": ["c"],
                    "reference": "r",
                },
                ensure_ascii=False,
            )
            + chr(10),
            encoding="utf-8",
        )

        class _Settings:
            inference_base_url = "https://provider.invalid"
            inference_model = "model"
            inference_api_key = "key"

        monkeypatch.setattr(judge_validation, "load_settings", lambda _environment: _Settings())

        class _Client:
            def __init__(self, inner: Any) -> None:
                self.client = inner
                # What a real `MeasuredClient` would have accumulated by the time the loop
                # ends — the provider's own counts, which is the whole point of measuring.
                self.usage = tier2.JudgeUsage(
                    calls=3, input_tokens=900, cached_input_tokens=100, output_tokens=200
                )

        monkeypatch.setattr(tier2, "MeasuredClient", _Client)
        monkeypatch.setattr(tier2, "build_judge", lambda **_kwargs: {"faithfulness": object()})

        async def _score(_name: str, _metric: Any, _sample: Any) -> float:
            if raises:
                raise RuntimeError("the provider went away mid-run")
            return 0.5

        monkeypatch.setattr(tier2, "score_one", _score)

        recorded: list[tuple[str, tier2.JudgeUsage]] = []

        async def _record(_settings: Any, usage: tier2.JudgeUsage) -> dict[str, object]:
            recorded.append((Activity.RETRIEVAL_EVAL_TIER2.value, usage))
            return {"activity": Activity.RETRIEVAL_EVAL_TIER2.value, **usage.as_json()}

        monkeypatch.setattr(judge_validation, "record_tier2_spend", _record)
        return recorded

    def test_the_judges_measured_tokens_are_filed_under_tier_twos_activity(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        recorded = self._wire(monkeypatch, tmp_path)

        status, payload = asyncio.run(judge_validation.emit(tmp_path, size=1))

        assert status == judge_validation.EXIT_OK
        assert [activity for activity, _ in recorded] == [Activity.RETRIEVAL_EVAL_TIER2.value]
        # The provider's own counts, not a re-estimate from the number of judgments.
        assert recorded[0][1].as_json() == {
            "calls": 3,
            "input_tokens": 900,
            "cached_input_tokens": 100,
            "output_tokens": 200,
        }
        assert payload["spend"] == {
            "activity": "retrieval_eval_tier2",
            "calls": 3,
            "input_tokens": 900,
            "cached_input_tokens": 100,
            "output_tokens": 200,
        }

    def test_the_written_evidence_carries_the_activity_the_spend_was_filed_under(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        """So a run's report can be checked against the ledger rather than only trusted."""
        self._wire(monkeypatch, tmp_path)

        asyncio.run(judge_validation.emit(tmp_path, size=1))

        written = json.loads(
            (tmp_path / judge_validation.VALIDATION_DIR / judge_validation.JUDGE_SCORES).read_text(
                encoding="utf-8"
            )
        )
        assert written["spend"]["activity"] == "retrieval_eval_tier2"
        assert written["judge_reasoning_effort"] == tier2.JUDGE_REASONING_EFFORT

    def test_a_run_that_fails_part_way_still_records_what_it_spent(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        """The provider bills for what it already answered, so an abandoned run has cost
        money — and leaving that out would understate the activity by whatever failures cost."""
        recorded = self._wire(monkeypatch, tmp_path, raises=True)

        with pytest.raises(RuntimeError):
            asyncio.run(judge_validation.emit(tmp_path, size=1))

        assert [activity for activity, _ in recorded] == [Activity.RETRIEVAL_EVAL_TIER2.value]


class TestUnrunnable:
    """Every way the validation cannot run says so and exits 2 — never a number."""

    def _grounded(self, directory: Path) -> None:
        (directory / "answers.jsonl").write_text(
            json.dumps(
                {
                    "pair_id": "ar-1",
                    "language": "ar",
                    "question": "q",
                    "answer": "a",
                    "retrieved_contexts": ["c"],
                    "reference": "r",
                }
            )
            + chr(10),
            encoding="utf-8",
        )

    def test_no_grounded_arabic_rows_is_unrunnable_and_counts_what_there_was(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "answers.jsonl").write_text(
            json.dumps(
                {
                    "pair_id": "ar-1",
                    "language": "ar",
                    "question": "q",
                    "answer": "a",
                    "retrieved_contexts": [],
                    "reference": "r",
                }
            )
            + chr(10),
            encoding="utf-8",
        )

        status, payload = asyncio.run(judge_validation.emit(tmp_path, size=5))

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert payload["arabic_rows"] == 1
        assert not (tmp_path / judge_validation.VALIDATION_DIR).exists()

    def test_an_unconfigured_provider_is_unrunnable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._grounded(tmp_path)

        class _Unconfigured:
            inference_base_url: str | None = None
            inference_model: str | None = None
            inference_api_key: str | None = None

        class _Keyless(_Unconfigured):
            inference_base_url = "https://provider.invalid"
            inference_model = "model"

        for settings in (_Unconfigured(), _Keyless()):
            monkeypatch.setattr(
                judge_validation, "load_settings", lambda _environment, s=settings: s
            )

            status, payload = asyncio.run(judge_validation.emit(tmp_path, size=5))

            assert status == judge_validation.EXIT_UNRUNNABLE
            assert "not configured" in str(payload["error"])

    def test_agreeing_before_the_judge_has_scored_is_unrunnable(self, tmp_path: Path) -> None:
        status, payload = judge_validation.agree(tmp_path, write=True)

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert "Run `emit` first" in str(payload["error"])

    def test_two_sides_that_scored_nothing_in_common_are_unrunnable(self, tmp_path: Path) -> None:
        target = tmp_path / judge_validation.VALIDATION_DIR
        target.mkdir(parents=True)
        (target / judge_validation.JUDGE_SCORES).write_text(
            json.dumps({"scores": _scores([("a", "faithfulness", 0.9)])}), encoding="utf-8"
        )
        (target / judge_validation.EVALUATOR_SCORES).write_text(
            json.dumps({"scores": _scores([("b", "faithfulness", 0.9)])}), encoding="utf-8"
        )

        status, payload = judge_validation.agree(tmp_path, write=True)

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert payload["error"] == "No judgment was scored by both sides."
        assert not (target / judge_validation.AGREEMENT_EVIDENCE).exists()


class TestCommandLine:
    def test_agree_prints_the_evidence_and_exits_with_its_status(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        rows = [("a", "faithfulness", 0.9), ("b", "faithfulness", 0.1)]
        TestAgree()._write(tmp_path, _scores(rows), _scores(rows))

        status = judge_validation.main(["agree", "--gold", str(tmp_path), "--no-write"])

        assert status == judge_validation.EXIT_OK
        assert json.loads(capsys.readouterr().out)["wrote_gate_file"] is False
        assert not (tmp_path / tier2.AGREEMENT_FILE).exists()

    def test_emit_runs_through_the_same_entry_point(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "answers.jsonl").write_text("", encoding="utf-8")

        status = judge_validation.main(["emit", "--gold", str(tmp_path), "--size", "3"])

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert json.loads(capsys.readouterr().out)["arabic_rows"] == 0


AUTHORIZED_JUDGE_REPLACEMENT = {"deepseek-ai/DeepSeek-V4-Flash-0731": "deepseek-flash"}
"""The judge the committed validation measured, and the served model that replaced it by founder
decision (2026-11-07, the previous provider's retirement). The validation does not yet cover the
replacement: it is owed, and a judge change other than exactly this one still fails."""


class TestCommittedValidation:
    """Every committed Arabic validation is what `agree` computes from its committed scores, and
    the gate file stands exactly when the current rate meets the minimum — a rate is never carried
    by hand, and a refused or absent one is never covered by a file left over from an earlier
    measurement or an earlier generation."""

    GOLD = REPOSITORY_ROOT / "eval" / "gold" / "v2"
    CURRENT = GOLD / judge_validation.VALIDATION_DIR
    ARCHIVED = CURRENT / "archive-2026-10-22"
    """The 2026-10-22 answers' measurement, archived with them on the 2026-12-12 regeneration."""

    @staticmethod
    def _evidence(directory: Path) -> dict[str, Any] | None:
        path = directory / judge_validation.AGREEMENT_EVIDENCE
        return dict(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None

    def _recomputed(self, source: Path, tmp_path: Path) -> Path:
        target = tmp_path / judge_validation.VALIDATION_DIR
        target.mkdir()
        for name in (judge_validation.JUDGE_SCORES, judge_validation.EVALUATOR_SCORES):
            shutil.copy(source / name, target / name)
        judge_validation.agree(tmp_path, write=True)
        return target

    @pytest.mark.parametrize("which", ["current", "archived"])
    def test_the_evidence_is_what_agree_computes(self, tmp_path: Path, which: str) -> None:
        source = self.CURRENT if which == "current" else self.ARCHIVED
        theirs = self._evidence(source)
        if theirs is None:
            # No current measurement: the answers were regenerated and the validation is owed.
            assert which == "current" and not (self.GOLD / tier2.AGREEMENT_FILE).exists()
            return
        target = self._recomputed(source, tmp_path)
        mine = json.loads(
            (target / judge_validation.AGREEMENT_EVIDENCE).read_text(encoding="utf-8")
        )
        assert {key: theirs.get(key) for key in mine} == mine

    def test_the_archived_gate_file_is_what_agree_wrote(self, tmp_path: Path) -> None:
        self._recomputed(self.ARCHIVED, tmp_path)
        mine = json.loads((tmp_path / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        theirs = json.loads((self.ARCHIVED / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert {key: theirs.get(key) for key in mine} == mine

    def test_the_gate_file_stands_exactly_when_the_current_rate_meets_the_minimum(
        self, tmp_path: Path
    ) -> None:
        evidence = self._evidence(self.CURRENT)
        meets = evidence is not None and evidence["agreement"] >= tier2.MINIMUM_AGREEMENT
        assert (self.GOLD / tier2.AGREEMENT_FILE).exists() is meets
        if not meets:
            return
        self._recomputed(self.CURRENT, tmp_path)
        mine = json.loads((tmp_path / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        theirs = json.loads((self.GOLD / tier2.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert {key: theirs.get(key) for key in mine} == mine

    def test_the_validation_is_of_the_judge_tier_two_runs(self) -> None:
        """The deployment's model as the judge, and the relevancy grade Tier 2 runs — or the
        one judge replacement the founder authorized, which leaves the validation owed. With no
        current measurement there is nothing to hold to it, and the gate is shut."""
        evidence = self._evidence(self.CURRENT)
        if evidence is None:
            assert not (self.GOLD / tier2.AGREEMENT_FILE).exists()
            return
        declared = economics_calibration.declared_configuration()["inference_model"]
        assert evidence["relevancy_instrument"] == relevancy.INSTRUMENT
        assert evidence["judge_model"] == declared or (
            AUTHORIZED_JUDGE_REPLACEMENT.get(evidence["judge_model"]) == declared
        )


class TestPopulation:
    """`population`: answer relevancy over every answer, the floor reported beside it."""

    def _wire(self, monkeypatch: Any, tmp_path: Path, languages: tuple[str, ...]) -> None:
        rows = [
            {
                "pair_id": f"{language}-{index}",
                "language": language,
                "question": "q",
                "answer": "a",
                "retrieved_contexts": [],
                "reference": "r",
            }
            for language in languages
            for index in range(2)
        ]
        (tmp_path / "answers.jsonl").write_text(
            "".join(json.dumps(row) + chr(10) for row in rows), encoding="utf-8"
        )
        (tmp_path / "manifest.json").write_text(
            json.dumps({"version": "v", "thresholds": {"tier2_answer_relevancy": 0.46}}),
            encoding="utf-8",
        )

        class _Settings:
            inference_base_url = "https://provider.invalid"
            inference_model = "model"
            inference_api_key = "key"

        class _Client:
            def __init__(self, inner: Any) -> None:
                self.client = inner
                self.usage = tier2.JudgeUsage(calls=4)

        asked: list[str | None] = []

        def _judge(**kwargs: Any) -> dict[str, object]:
            asked.append(kwargs["model"])
            return {tier2.ANSWER_RELEVANCY: object()}

        async def _score(_name: str, _metric: Any, sample: Any) -> float:
            return 0.62 if sample.language == "ar" else 0.5687

        async def _record(_settings: Any, usage: tier2.JudgeUsage) -> dict[str, object]:
            return usage.as_json()

        monkeypatch.setattr(judge_validation, "load_settings", lambda _environment: _Settings())
        monkeypatch.setattr(tier2, "MeasuredClient", _Client)
        monkeypatch.setattr(tier2, "build_judge", _judge)
        monkeypatch.setattr(tier2, "score_one", _score)
        monkeypatch.setattr(judge_validation, "record_tier2_spend", _record)
        self.asked = asked

    def test_every_answer_is_scored_and_the_floor_derived(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        self._wire(monkeypatch, tmp_path, ("ar", "en"))

        status, payload = asyncio.run(judge_validation.population(tmp_path))

        assert status == judge_validation.EXIT_OK
        assert payload["means"] == {"ar": 0.62, "en": 0.5687}
        assert payload["derived_floor"] == 0.46
        assert payload["previous_floor"] == 0.46
        assert payload["judge_model"] == "model"
        assert payload["relevancy_instrument"] == relevancy.INSTRUMENT
        assert payload["judge_reasoning_effort"] == tier2.JUDGE_REASONING_EFFORT
        assert self.asked == ["model"]
        written = judge_validation.population_file(tmp_path, "model")
        assert len(json.loads(written.read_text(encoding="utf-8"))["scores"]) == 4

    def test_a_population_missing_a_language_is_unrunnable(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        self._wire(monkeypatch, tmp_path, ("en",))

        status, payload = asyncio.run(judge_validation.population(tmp_path))

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert "Both languages" in payload["error"]

    def test_no_answers_is_unrunnable(self, tmp_path: Path) -> None:
        status, payload = asyncio.run(judge_validation.population(tmp_path))

        assert status == judge_validation.EXIT_UNRUNNABLE
        assert "gold_answers" in payload["error"]
