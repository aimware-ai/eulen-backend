"""Evidence-based evaluation: uncertainty, the evidence audit and the citation-alignment judge.

**Numbers are asserted against hand-computed values**, never recomputed the way the code computes
them: a test that repeats the implementation's arithmetic proves only that it is consistent with
itself. **The provider round trip is not exercised**, as in `test_judge_validation`; the judge is
a scripted double and everything the reported numbers depend on once verdicts exist is real.

**Two tests read the committed record** (`eval/gold/v2/answers.jsonl`), because the audit's
claim is about that file: that every citation in it verifies, and that it locates the gold
evidence exactly where §10.13's record says the 2026-10-22 generation had it.
"""

from __future__ import annotations

import asyncio
import json
import math
import statistics as stdlib_statistics
from pathlib import Path
from typing import Any

import pytest

from eulen.knowledge import citations
from tests.conftest import REPOSITORY_ROOT
from tools import citation_alignment, clients, retrieval_eval
from tools.evaluation import claims, evidence, gold, statistics, tier2

GOLD = REPOSITORY_ROOT / "eval" / "gold" / gold.CURRENT_VERSION

PASSAGE_ONE = (
    "(1) course material — Gene regulation, p. 14\n"
    "Transcription factors bind enhancers. Expression rose by 40 percent in treated cells."
)
PASSAGE_TWO = "(2) peer-reviewed or preprint literature — Cell cycle\nCyclins drive the cell cycle."


def _sample(answer: str, *, pair_id: str = "en-1", language: str = "en") -> tier2.Sample:
    return tier2.Sample(
        pair_id=pair_id,
        language=language,
        question="q",
        answer=answer,
        retrieved_contexts=(PASSAGE_ONE, PASSAGE_TWO),
        reference="Cyclins drive the cell cycle.",
    )


# ------------------------------------------------------------------------- statistics ---


class TestEstimate:
    def test_the_unclustered_error_is_the_ordinary_one(self) -> None:
        values = [0.2, 0.9, 0.4, 0.7, 1.0]
        measured = statistics.estimate(values)
        assert measured is not None
        expected = stdlib_statistics.stdev(values) / math.sqrt(len(values))
        assert measured.standard_error == pytest.approx(expected)
        assert measured.clusters == 5

    def test_clustering_widens_the_error_when_a_cluster_moves_together(self) -> None:
        # Mean 0.5; cluster a's residuals sum to 1, b's to -1; 2/1 · (1 + 1) / 16 = 0.25.
        clustered = statistics.estimate([1.0, 1.0, 0.0, 0.0], ["a", "a", "b", "b"])
        naive = statistics.estimate([1.0, 1.0, 0.0, 0.0])
        assert clustered is not None and naive is not None
        assert clustered.standard_error == pytest.approx(0.5)
        assert naive.standard_error == pytest.approx(math.sqrt(1 / 12))

    def test_singleton_clusters_reduce_to_the_ordinary_error(self) -> None:
        values = [0.1, 0.5, 0.8]
        clustered = statistics.estimate(values, ["x", "y", "z"])
        naive = statistics.estimate(values)
        assert clustered is not None and naive is not None
        assert clustered.standard_error == pytest.approx(naive.standard_error)

    def test_the_interval_is_the_mean_plus_or_minus_one_point_nine_six_errors(self) -> None:
        measured = statistics.estimate([0.0, 1.0])
        assert measured is not None and measured.interval is not None
        # stdev 0.7071 / sqrt(2) = 0.5.
        assert measured.interval == pytest.approx((0.5 - 1.959964 * 0.5, 0.5 + 1.959964 * 0.5))

    def test_no_spread_gives_no_interval_rather_than_certainty(self) -> None:
        measured = statistics.estimate([1.0] * 143)
        assert measured is not None
        assert measured.standard_error == 0
        assert measured.interval is None
        assert measured.as_json()["ci95"] is None

    def test_one_cluster_leaves_the_error_unknown(self) -> None:
        measured = statistics.estimate([1.0, 0.0], ["a", "a"])
        assert measured is not None
        assert measured.standard_error is None and measured.interval is None

    def test_nothing_to_estimate_is_none_and_a_misaligned_cluster_list_is_refused(self) -> None:
        assert statistics.estimate([]) is None
        with pytest.raises(ValueError, match="exactly one cluster"):
            statistics.estimate([1.0], ["a", "b"])


class TestPaired:
    def test_the_paired_difference_against_hand_arithmetic(self) -> None:
        before = {"a": 0.5, "b": 0.6, "c": 0.7}
        after = {"a": 0.6, "b": 0.8, "c": 0.7, "d": 1.0}
        compared = statistics.paired(before, after)
        assert compared is not None
        # Differences 0.1, 0.2, 0.0: mean 0.1, stdev 0.1, error 0.1 / sqrt(3).
        assert compared.difference.mean == pytest.approx(0.1)
        assert compared.difference.standard_error == pytest.approx(0.1 / math.sqrt(3))
        assert compared.correlation == pytest.approx(0.5)
        assert compared.unmatched == 1
        assert compared.distinguishable is False  # 0.1 ± 0.113 spans zero

    def test_a_consistent_shift_is_distinguishable(self) -> None:
        before = {str(i): 0.5 for i in range(20)}
        after = {str(i): 0.7 + (0.01 if i % 2 else -0.01) for i in range(20)}
        compared = statistics.paired(before, after)
        assert compared is not None and compared.distinguishable

    def test_nothing_in_common_is_none(self) -> None:
        assert statistics.paired({"a": 1.0}, {"b": 1.0}) is None

    def test_compare_reads_two_reports_and_refuses_one_without_per_sample_scores(self) -> None:
        before = {"per_language": {"en": {"per_sample": {"m": {"a": 0.0, "b": 1.0}}}}}
        after = {"per_language": {"en": {"per_sample": {"m": {"a": 1.0, "b": 1.0}}}}}
        compared = statistics.compare(before, after)
        assert compared["en"]["m"]["mean"] == 0.5
        assert compared["en"]["m"]["before"] == 0.5 and compared["en"]["m"]["after"] == 1.0
        with pytest.raises(ValueError, match="nothing can be paired"):
            statistics.compare({"per_language": {"en": {"faithfulness": 0.7}}}, after)


# ------------------------------------------------------------------- tier 2's report ---


class TestTierTwoUncertainty:
    def test_the_report_keeps_each_score_and_its_error(self) -> None:
        class _Metric:
            def __init__(self) -> None:
                self.values = iter([0.0, 1.0])

            async def ascore(self, **_kwargs: Any) -> float:
                return next(self.values)

        samples = [
            tier2.Sample("en-1", "en", "q", "a", ("c",), "r"),
            tier2.Sample("en-2", "en", "q", "a", ("c",), "r"),
        ]
        report = asyncio.run(
            tier2.judge(
                samples,
                metrics={tier2.FAITHFULNESS: _Metric()},
                version="v",
                judge_model="m",
                agreement={},
            )
        )
        english = report.as_json()["per_language"]["en"]  # type: ignore[index]
        assert english[statistics.PER_SAMPLE] == {tier2.FAITHFULNESS: {"en-1": 0.0, "en-2": 1.0}}
        assert english[tier2.FAITHFULNESS] == 0.5
        assert english["uncertainty"][tier2.FAITHFULNESS]["standard_error"] == 0.5


# -------------------------------------------------------------------- evidence audit ---


class TestPassagesSeen:
    def test_the_label_line_is_read_and_the_page_kept(self) -> None:
        first, second = evidence.passages_seen((PASSAGE_ONE, PASSAGE_TWO))
        assert first.document_title == "Gene regulation" and first.page == 14
        assert first.disclosure == "course material"
        assert first.text.startswith("Transcription factors")
        assert second.page is None and second.text == "Cyclins drive the cell cycle."

    def test_an_unlabelled_context_is_numbered_by_its_position(self) -> None:
        (passage,) = evidence.passages_seen(("plain passage text",))
        assert passage.text == "plain passage text" and passage.page is None

    def test_a_label_naming_another_position_is_refused(self) -> None:
        with pytest.raises(evidence.EvidenceRecordError, match="labelled passage 2"):
            evidence.passages_seen((PASSAGE_TWO,))


class TestAudit:
    def test_a_verified_citation_on_the_gold_evidence(self) -> None:
        answer = 'Growth is driven: "Cyclins drive the cell cycle" [2].'
        audited = evidence.audit_answer(_sample(answer))
        assert audited.verdicts == {"verified": 1}
        assert audited.reference_retrieved and audited.reference_cited
        assert audited.unverifiable_attributions == 0

    def test_each_kind_of_failure_is_counted_and_breaches(self) -> None:
        answer = (
            '"Cyclins stop the cell cycle" [2]. '  # not in the passage
            '"Cyclins drive the cell cycle" [7]. '  # no passage 7
            '"Transcription factors bind enhancers" [1, p. 9]. '  # not that page
            '"Transcription factors bind enhancers" [1, ch. 3].'  # unreadable marker
        )
        audited = evidence.audit_answer(_sample(answer))
        assert audited.verdicts == {
            citations.Verdict.QUOTE_NOT_FOUND.value: 1,
            citations.Verdict.UNKNOWN_PASSAGE.value: 1,
            citations.Verdict.PAGE_MISMATCH.value: 1,
            citations.Verdict.UNPARSEABLE_MARKER.value: 1,
        }
        assert audited.reference_retrieved and not audited.reference_cited
        (breach,) = evidence.Report(audits=(audited,)).failures()
        assert "en.citation_integrity" in breach and "en-1 (4 of 4)" in breach

    def test_bare_numbers_are_unverifiable_attributions_and_a_quoted_one_is_not(self) -> None:
        answer = 'Enhancers matter [1]. Cells divide [2], [1]. "Cyclins drive the cell cycle" [2].'
        audited = evidence.audit_answer(_sample(answer))
        assert audited.unverifiable_attributions == 3
        assert audited.verdicts == {"verified": 1}

    def test_integrity_is_clustered_by_answer(self) -> None:
        good = evidence.audit_answer(
            _sample('"Cyclins drive the cell cycle" [2]. "Transcription factors" [1].')
        )
        bad = evidence.audit_answer(
            _sample('"No such words" [2]. "Nor these" [1].', pair_id="en-2")
        )
        reported = evidence.Report(audits=(good, bad)).as_json()["per_language"]["en"]
        integrity = reported["citation_integrity"]
        # Four citations, two answers: mean 0.5; each answer's residuals sum to ±1; 2 · 2 / 16.
        assert integrity["mean"] == 0.5 and integrity["clusters"] == 2
        assert integrity["standard_error"] == pytest.approx(math.sqrt(0.25), abs=1e-4)


class TestCommittedRecord:
    """The audit's claims about the answers Tier 2 actually judges."""

    def test_every_citation_in_the_committed_answers_verifies(self) -> None:
        report = evidence.audit(tier2.read_samples(GOLD / tier2.ANSWERS_FILE))
        assert report.failures() == ()
        assert sum(audit.citations for audit in report.audits) > 0

    def test_the_gold_evidence_is_located_where_the_generation_record_says(self) -> None:
        # §10.13, the 2026-10-22 regeneration: the reference quote is in the retrieved
        # passages on 86 English and 76 Arabic turns.
        report = evidence.audit(tier2.read_samples(GOLD / tier2.ANSWERS_FILE))
        located = {
            language: sum(
                1 for a in report.audits if a.language == language and a.reference_retrieved
            )
            for language in gold.LANGUAGES
        }
        assert located == {"en": 86, "ar": 76}


# ------------------------------------------------------------------ citation alignment ---


class TestClaimUnits:
    def test_the_claim_is_the_sentence_carrying_the_citation(self) -> None:
        answer = 'First point. It rose: "Expression rose by 40 percent." [1] Next point.'
        (citation,) = citations.extract(answer)
        assert claims.claim_of(answer, citation.span) == (
            'It rose: "Expression rose by 40 percent." [1]'
        )

    def test_arabic_sentence_ends_are_sentence_ends(self) -> None:
        answer = "ما السبب؟ يقول المصدر «ترتفع النسبة» [1]. ثم"
        (citation,) = citations.extract(answer)
        assert claims.claim_of(answer, citation.span) == "يقول المصدر «ترتفع النسبة» [1]."

    def test_a_figure_counts_only_in_the_sentences_own_words(self) -> None:
        assert claims.states_figure('It rose by 40%: "expression rose" [1]')
        assert not claims.states_figure('1. It rose: "by 40 percent" [1, p. 14]')

    def test_units_are_the_distinct_verified_citations(self) -> None:
        answer = (
            '"Cyclins drive the cell cycle" [2]. "Cyclins drive the cell cycle" [2]. '
            '"Invented words" [1]. It rose by 40 percent: "Expression rose by 40 percent" [1].'
        )
        found = claims.units([_sample(answer)])
        assert [unit.id for unit in found] == ["en-1#1", "en-1#2"]
        assert [unit.index for unit in found] == [2, 1]
        assert found[1].figure and not found[0].figure
        assert found[0].passage == PASSAGE_TWO

    def test_every_unit_in_the_committed_record_quotes_its_own_passage(self) -> None:
        found = claims.units(tier2.read_samples(GOLD / tier2.ANSWERS_FILE))
        assert found
        for unit in found:
            assert unit.quote in unit.claim
            assert unit.passage.startswith(f"({unit.index}) ")


def _unit(unit_id: str = "en-1#1", pair_id: str = "en-1", claim: str = "c") -> claims.Unit:
    return claims.Unit(
        id=unit_id, pair_id=pair_id, language="en", claim=claim, quote="q", index=1, passage="p"
    )


class TestVerdicts:
    def test_score_majority_and_every_trial(self) -> None:
        split = claims.Judged(_unit(), ("supported", "unsupported", None))
        assert split.score == 0.5 and not split.supported_every_trial
        assert claims.majority(split.verdicts) is None
        unanimous = claims.Judged(_unit(), ("supported",) * 3)
        assert unanimous.score == 1.0 and unanimous.supported_every_trial
        undecided = claims.Judged(_unit(), ("unknown", "unknown", None))
        assert undecided.score is None and claims.majority(undecided.verdicts) == "unknown"

    def test_a_failed_call_costs_its_trial_only(self) -> None:
        class _Llm:
            def __init__(self) -> None:
                self.calls = 0

            async def agenerate(self, prompt: str, _model: Any) -> claims.Alignment:
                self.calls += 1
                assert "Sentence from the answer: claim text" in prompt
                if self.calls == 2:
                    raise RuntimeError("provider hiccup")
                return claims.Alignment(verdict="supported")

        llm = _Llm()
        judge = claims.AlignmentJudge(llm)  # type: ignore[arg-type]
        (judged,) = asyncio.run(claims.judge([_unit(claim="claim text")], judge))
        assert judged.verdicts == ("supported", None, "supported")
        assert llm.calls == claims.TRIALS

    def test_the_report_clusters_by_answer_and_lists_what_failed(self) -> None:
        judged = (
            claims.Judged(_unit("en-1#1", "en-1"), ("supported",) * 3),
            claims.Judged(_unit("en-1#2", "en-1", claim="rose 40%"), ("unsupported",) * 3),
            claims.Judged(_unit("en-2#1", "en-2"), ("supported", "supported", "unknown")),
            claims.Judged(_unit("en-3#1", "en-3"), ("unknown",) * 3),
        )
        report = claims.Report(version="v2", judge_model="m", judged=judged, agreement={})
        english = report.as_json()["per_language"]["en"]
        assert english["citations"] == 4 and english["scored"] == 3 and english["undecided"] == 1
        alignment = english[claims.METRIC]
        assert alignment["mean"] == pytest.approx(2 / 3, abs=1e-4)
        assert alignment["clusters"] == 2
        assert english[claims.ALL_TRIALS]["mean"] == 0.25
        assert english[claims.FIGURES]["mean"] == 0.0
        assert [entry["id"] for entry in english["not_supported"]] == ["en-1#2"]
        assert english[statistics.CLUSTERS]["en-1#2"] == "en-1"
        assert report.as_json()["floor"] is None


class TestValidationGate:
    def _record(self, directory: Path, **overrides: Any) -> None:
        record = {
            "agreement": {"ar": 0.8},
            "judge_model": "m",
            "instrument": claims.INSTRUMENT,
            **overrides,
        }
        (directory / claims.AGREEMENT_FILE).write_text(json.dumps(record), encoding="utf-8")

    def test_english_needs_no_validation(self, tmp_path: Path) -> None:
        assert claims.require_validated(tmp_path, ("en",), judge_model="m") == {}

    def test_arabic_is_refused_without_a_record(self, tmp_path: Path) -> None:
        with pytest.raises(claims.AlignmentNotValidatedError, match="No ar agreement"):
            claims.require_validated(tmp_path, ("en", "ar"), judge_model="m")

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"agreement": {"ar": 0.69}}, "below"),
            ({"judge_model": "other"}, "re-run the validation"),
            ({"instrument": "0" * 16}, "re-run the validation"),
        ],
    )
    def test_arabic_is_refused_on_a_low_or_foreign_record(
        self, tmp_path: Path, overrides: dict[str, Any], message: str
    ) -> None:
        self._record(tmp_path, **overrides)
        with pytest.raises(claims.AlignmentNotValidatedError, match=message):
            claims.require_validated(tmp_path, ("ar",), judge_model="m")

    def test_a_valid_record_opens_arabic(self, tmp_path: Path) -> None:
        self._record(tmp_path)
        assert claims.require_validated(tmp_path, ("ar",), judge_model="m") == {"ar": 0.8}


class TestAgreement:
    def test_proportion_and_kappa_against_hand_arithmetic(self) -> None:
        judge = {"a": "supported", "b": "supported", "c": "supported", "d": "unsupported"}
        rater = {"a": "supported", "b": "supported", "c": "unsupported", "d": "unsupported"}
        # Observed 3/4; chance (3·2 + 1·2) / 16 = 1/2; kappa (0.75 - 0.5) / 0.5 = 0.5.
        measured = citation_alignment.agreement(judge, rater)
        assert measured["agreement"] == 0.75 and measured["kappa"] == 0.5
        assert measured["degenerate"] is False

    def test_a_tied_judge_is_not_counted(self) -> None:
        measured = citation_alignment.agreement({"a": None, "b": "supported"}, {"a": "x", "b": "y"})
        assert measured["citations"] == 1

    def _evidence(
        self, directory: Path, judged: dict[str, list[str]], rated: dict[str, str], **extra: Any
    ) -> None:
        target = directory / "validation" / citation_alignment.EVIDENCE_DIR
        target.mkdir(parents=True)
        (target / citation_alignment.JUDGE_VERDICTS).write_text(
            json.dumps(
                {"judge_model": "m", "instrument": claims.INSTRUMENT, "verdicts": judged, **extra}
            ),
            encoding="utf-8",
        )
        (target / citation_alignment.RATER_VERDICTS).write_text(
            json.dumps({"verdicts": rated, "rater": "blind evaluator"}), encoding="utf-8"
        )

    def test_a_passing_agreement_is_written_beside_the_set(self, tmp_path: Path) -> None:
        judged = {f"ar-{i}#1": ["supported"] * 3 for i in range(7)}
        judged |= {f"ar-{i}#1": ["unsupported"] * 3 for i in range(7, 10)}
        rated = {key: verdicts[0] for key, verdicts in judged.items()}
        rated["ar-0#1"] = "unsupported"  # nine of ten agree
        self._evidence(tmp_path, judged, rated)
        status, record = citation_alignment.agree(tmp_path)
        assert status == retrieval_eval.EXIT_OK and record["agreement"] == {"ar": 0.9}
        written = json.loads((tmp_path / claims.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert written["instrument"] == claims.INSTRUMENT and written["rater"] == "blind evaluator"

    def test_a_degenerate_agreement_validates_nothing(self, tmp_path: Path) -> None:
        judged = {f"ar-{i}#1": ["supported"] * 3 for i in range(20)}
        self._evidence(tmp_path, judged, dict.fromkeys(judged, "supported"))
        status, record = citation_alignment.agree(tmp_path)
        assert status == citation_alignment.EXIT_BELOW_FLOOR
        assert record["measurement"]["degenerate"] and record["agreement"] == {}
        assert not (tmp_path / claims.AGREEMENT_FILE).exists()

    def test_verdicts_from_another_instrument_or_not_verdicts_are_refused(
        self, tmp_path: Path
    ) -> None:
        self._evidence(tmp_path, {"a": ["supported"]}, {"a": "yes"})
        status, record = citation_alignment.agree(tmp_path)
        assert status == retrieval_eval.EXIT_UNRUNNABLE and "not verdicts" in record["error"]
        other = tmp_path / "other"
        self._evidence(other, {"a": ["supported"]}, {"a": "supported"}, instrument="old")
        status, record = citation_alignment.agree(other)
        assert status == retrieval_eval.EXIT_UNRUNNABLE
        assert "another instrument" in record["error"]


class TestJudgeRun:
    def test_judge_records_spend_and_reports_per_language(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for name in (gold.CORPUS_FILE, gold.PAIRS_FILE, gold.MANIFEST_FILE):
            (tmp_path / name).write_text((GOLD / name).read_text(encoding="utf-8"), "utf-8")
        (tmp_path / tier2.ANSWERS_FILE).write_text(
            json.dumps(
                {
                    "pair_id": "en-1",
                    "language": "en",
                    "question": "q",
                    "answer": '"Cyclins drive the cell cycle" [2].',
                    "retrieved_contexts": [PASSAGE_ONE, PASSAGE_TWO],
                    "reference": "r",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        class _Settings:
            inference_base_url = "https://provider.invalid"
            inference_model = "m"
            inference_api_key = "key"

        class _Client:
            def __init__(self, _inner: Any) -> None:
                self.client = object()
                self.usage = tier2.JudgeUsage(calls=3, input_tokens=900, output_tokens=30)

        class _Judge:
            async def verdicts(self, _unit: claims.Unit) -> tuple[str, ...]:
                return ("supported",) * claims.TRIALS

        recorded: list[tier2.JudgeUsage] = []

        async def _record(_settings: Any, usage: tier2.JudgeUsage) -> dict[str, object]:
            recorded.append(usage)
            return {"activity": "retrieval_eval_tier2"}

        monkeypatch.setattr(citation_alignment, "load_settings", lambda _env: _Settings())
        monkeypatch.setattr(clients, "model", lambda _settings: object())
        monkeypatch.setattr(tier2, "MeasuredClient", _Client)
        monkeypatch.setattr(claims, "build_judge", lambda **_kwargs: _Judge())
        monkeypatch.setattr(citation_alignment, "record_tier2_spend", _record)

        status, payload = asyncio.run(citation_alignment.run_judge(tmp_path, ("en",)))
        assert status == retrieval_eval.EXIT_OK
        assert payload["per_language"]["en"][claims.METRIC]["mean"] == 1.0
        assert recorded and recorded[0].input_tokens == 900

    def test_arabic_is_refused_at_the_command_line(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / tier2.ANSWERS_FILE).write_text("", encoding="utf-8")

        class _Settings:
            inference_model = "m"

        monkeypatch.setattr(citation_alignment, "load_settings", lambda _env: _Settings())
        status = citation_alignment.main(["judge", "--gold", str(tmp_path), "--language", "ar"])
        assert status == retrieval_eval.EXIT_UNRUNNABLE


class TestCompareCommand:
    def test_compare_prints_paired_differences(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        before, after = tmp_path / "before.json", tmp_path / "after.json"
        before.write_text(
            json.dumps({"per_language": {"en": {"per_sample": {"m": {"a": 0.0, "b": 0.5}}}}}),
            "utf-8",
        )
        after.write_text(
            json.dumps({"per_language": {"en": {"per_sample": {"m": {"a": 0.5, "b": 0.5}}}}}),
            "utf-8",
        )
        assert retrieval_eval.main(["--compare", str(before), str(after)]) == retrieval_eval.EXIT_OK
        printed = json.loads(capsys.readouterr().out)
        assert printed["compare"]["en"]["m"]["mean"] == 0.25

    def test_an_unpairable_report_is_unrunnable(self, tmp_path: Path) -> None:
        report = tmp_path / "old.json"
        report.write_text(json.dumps({"per_language": {"en": {"faithfulness": 0.7}}}), "utf-8")
        assert (
            retrieval_eval.main(["--compare", str(report), str(report)])
            == retrieval_eval.EXIT_UNRUNNABLE
        )
