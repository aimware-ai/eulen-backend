"""Evidence-based evaluation: uncertainty, the evidence audit and the two evidence judgments.

**Numbers are asserted against hand-computed values**, never recomputed the way the code computes
them: a test that repeats the implementation's arithmetic proves only that it is consistent with
itself. **The provider round trip is not exercised**, as in `test_judge_validation`; the judge is
a scripted double and everything the reported numbers depend on once verdicts exist is real.

**Three tests read the committed record** (`eval/gold/v2/answers.jsonl`), because the audit's
claim is about that file: that every citation in it verifies, that it locates the gold evidence
exactly where the generation's own record says it was, and that those answers clear the
`evidence_reference_cited` floor, naming the answers that did not cite it. The file holds run
49891074186's 96 English answers until that run is resumed; its other ten and every Arabic answer
are still to come, so resuming it changes these figures.
"""

from __future__ import annotations

import asyncio
import json
import math
import statistics as stdlib_statistics
from pathlib import Path
from typing import Any, cast

import pytest

from eulen.knowledge import citations
from tests.conftest import REPOSITORY_ROOT
from tools import clients, evidence_judge, retrieval_eval
from tools.evaluation import claims, evidence, gold, statistics, tier2

GOLD = REPOSITORY_ROOT / "eval" / "gold" / gold.CURRENT_VERSION
FLOORS = {"evidence_reference_cited": 0.7}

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
        reference, integrity = evidence.Report(audits=(audited,)).failures(FLOORS)
        assert "en.citation_integrity" in integrity and "en-1 (4 of 4)" in integrity
        assert reference.startswith("en.reference_cited 0.0000 < 0.7000") and "(en-1)" in reference

    def test_the_reference_cited_floor_names_every_answer_that_missed(self) -> None:
        cited = '"Cyclins drive the cell cycle" [2].'
        uncited = '"Transcription factors bind enhancers" [1].'
        audits = (
            evidence.audit_answer(_sample(cited, pair_id="en-1")),
            evidence.audit_answer(_sample(cited, pair_id="en-2")),
            evidence.audit_answer(_sample(uncited, pair_id="en-3")),
        )
        report = evidence.Report(audits=audits)
        # Two of three cited it: 0.6667 clears 0.60 and breaches 0.70.
        assert report.failures({"evidence_reference_cited": 0.6}) == ()
        (breach,) = report.failures(FLOORS)
        assert "0.6667 < 0.7000" in breach and "1 of 3" in breach and "(en-3)" in breach
        assert report.as_json()["per_language"]["en"]["reference_not_cited"] == ["en-3"]

    def test_a_missing_floor_is_a_breach_not_a_pass(self) -> None:
        audited = evidence.audit_answer(_sample('"Cyclins drive the cell cycle" [2].'))
        assert evidence.Report(audits=(audited,)).failures({}) == (
            "no evidence_reference_cited floor is configured",
        )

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
        assert not any(evidence.CITATION_INTEGRITY in b for b in report.failures(FLOORS))
        assert sum(audit.citations for audit in report.audits) > 0

    def test_the_committed_answers_clear_the_reference_cited_floor(self) -> None:
        # Run 49891074186 cited the gold passage on 84 of its 96 English turns, all of which had
        # it, above the manifest's 0.70; the twelve that did not are named. No Arabic answer is
        # recorded yet, and none is reported as a score.
        loaded = gold.load(GOLD)
        report = evidence.audit(tier2.read_samples(GOLD / tier2.ANSWERS_FILE))
        assert report.failures(loaded.manifest.thresholds) == ()
        reported = report.as_json()["per_language"]
        assert reported["en"]["reference_cited"]["mean"] == 0.875
        assert reported["ar"]["reference_cited"] is None
        assert [len(reported[lang]["reference_not_cited"]) for lang in ("en", "ar")] == [12, 0]

    def test_the_gold_evidence_is_located_where_the_generation_record_says(self) -> None:
        # `validation/generation-run/generation-en-part1.json`: 96 English turns answered, every
        # one grounded, and no Arabic turn asked yet.
        report = evidence.audit(tier2.read_samples(GOLD / tier2.ANSWERS_FILE))
        located = {
            language: sum(
                1 for a in report.audits if a.language == language and a.reference_retrieved
            )
            for language in gold.LANGUAGES
        }
        assert located == {"en": 96, "ar": 0}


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
        judges = claims.Judges(llm)  # type: ignore[arg-type]
        (judged,) = asyncio.run(claims.judge([_unit(claim="claim text")], judges))
        assert judged.verdicts == ("supported", None, "supported")
        assert llm.calls == claims.TRIALS

    def test_the_report_clusters_by_answer_and_lists_what_failed(self) -> None:
        judged = (
            claims.Judged(_unit("en-1#1", "en-1"), ("supported",) * 3),
            claims.Judged(_unit("en-1#2", "en-1", claim="rose 40%"), ("unsupported",) * 3),
            claims.Judged(_unit("en-2#1", "en-2"), ("supported", "supported", "unknown")),
            claims.Judged(_unit("en-3#1", "en-3"), ("unknown",) * 3),
        )
        report = claims.Report(
            version="v2", judge_model="m", judged=judged, supported=(), agreement={}
        )
        english = report.as_json()["per_language"]["en"]
        assert english["citations"] == 4 and english["citations_scored"] == 3
        alignment = english[claims.CITATION_ALIGNMENT]
        assert alignment["mean"] == pytest.approx(2 / 3, abs=1e-4)
        assert alignment["clusters"] == 2
        assert english[claims.ALL_TRIALS]["mean"] == 0.25
        assert english[claims.FIGURES]["mean"] == 0.0
        assert [entry["id"] for entry in english["not_supported"]] == ["en-1#2"]
        assert english[statistics.CLUSTERS]["en-1#2"] == "en-1"
        assert report.as_json()["instruments"] == claims.INSTRUMENTS


def _answer(pair_id: str = "en-1", language: str = "en") -> claims.Answer:
    return claims.Answer(pair_id=pair_id, language=language, text="t", cited=("p",))


JUDGED_FLOORS = {
    "claims_citation_alignment": 0.9,
    "claims_claim_support": 0.8,
    "tier2_min_coverage": 0.9,
}


class TestClaimSupport:
    def test_the_answer_is_judged_as_released_with_the_passages_it_cites(self) -> None:
        answer = 'Enhancers matter [1]. Growth: "Cyclins drive the cell cycle" [2].'
        (released,) = claims.answers([_sample(answer)])
        assert "[1]" not in released.text and '"Cyclins drive the cell cycle" [2]' in released.text
        assert released.cited == (PASSAGE_TWO,)

    def test_an_answer_scores_the_mean_share_of_fully_supported_claims(self) -> None:
        judged = claims.SupportJudged(
            _answer(),
            (
                ("supported", "supported", "partly", "uncited"),  # 2 of 4
                ("supported", "supported", "supported", "uncited"),  # 3 of 4
                None,  # a failed trial is left out, never scored as either side
            ),
        )
        assert judged.score == pytest.approx(0.625)
        assert judged.uncited == pytest.approx(0.25)
        assert claims.SupportJudged(_answer(), ((), None, ())).score is None

    def test_a_failed_call_costs_its_trial_only(self) -> None:
        class _Llm:
            def __init__(self) -> None:
                self.calls = 0

            async def agenerate(self, prompt: str, _model: Any) -> claims.ClaimSupport:
                self.calls += 1
                assert "Answer:\nthe answer" in prompt and "Cited passages:\n(none)" in prompt
                if self.calls == 1:
                    raise RuntimeError("provider hiccup")
                return claims.ClaimSupport(
                    claims=[claims.ClaimJudgment(claim="c", support="partly")]
                )

        llm = _Llm()
        answer = claims.Answer(pair_id="en-1", language="en", text="the answer", cited=())
        (judged,) = asyncio.run(claims.judge_support([answer], claims.Judges(llm)))  # type: ignore[arg-type]
        assert judged.trials == (None, ("partly",), ("partly",))
        assert judged.score == 0.0 and llm.calls == claims.TRIALS

    def test_the_run_passes_only_above_both_floors_with_enough_scored(self) -> None:
        aligned = tuple(
            claims.Judged(_unit(f"en-{i}#1", f"en-{i}"), ("supported",) * 3) for i in range(10)
        )
        supported = tuple(
            claims.SupportJudged(_answer(f"en-{i}"), (("supported",),) * 3) for i in range(10)
        )
        passing = claims.Report("v2", "m", aligned, supported, {})
        assert passing.failures(JUDGED_FLOORS) == ()
        weak = claims.Report(
            "v2",
            "m",
            aligned,
            (
                *supported[:7],
                *(
                    claims.SupportJudged(_answer(f"en-{i}"), (("uncited",),) * 3)
                    for i in range(7, 10)
                ),
            ),
            {},
        )
        assert weak.failures(JUDGED_FLOORS) == ("en.claim_support 0.7000 < 0.8000",)
        sparse = claims.Report(
            "v2",
            "m",
            (
                *aligned[:8],
                *(
                    claims.Judged(_unit(f"en-{i}#1", f"en-{i}"), ("unknown",) * 3)
                    for i in range(8, 10)
                ),
            ),
            supported,
            {},
        )
        assert sparse.failures(JUDGED_FLOORS) == (
            "en.citation_alignment scored 8 of 10 (0.8000) < 0.9000 minimum coverage",
        )

    def test_a_judgment_with_no_floor_breaches(self) -> None:
        report = claims.Report(
            "v2",
            "m",
            (claims.Judged(_unit(), ("supported",) * 3),),
            (claims.SupportJudged(_answer(), (("supported",),)),),
            {},
        )
        assert report.failures({"tier2_min_coverage": 0.9}) == (
            "en.citation_alignment has no configured claims_citation_alignment floor",
            "en.claim_support has no configured claims_claim_support floor",
        )

    def test_the_report_carries_both_judgments_per_language(self) -> None:
        report = claims.Report(
            "v2",
            "m",
            (),
            (
                claims.SupportJudged(_answer("en-1"), (("supported", "uncited"),) * 3),
                claims.SupportJudged(_answer("en-2"), (("supported",),) * 3),
            ),
            {},
        )
        english = report.as_json()["per_language"]["en"]
        assert english[claims.CLAIM_SUPPORT]["mean"] == 0.75
        assert english[claims.UNCITED]["mean"] == 0.25
        assert english["claim_classes"] == {
            "supported": 6,
            "partly": 0,
            "unsupported": 0,
            "uncited": 3,
        }
        assert english[statistics.PER_SAMPLE][claims.CLAIM_SUPPORT] == {"en-1": 0.5, "en-2": 1.0}


async def test_the_claim_judges_are_sent_with_thinking_off() -> None:
    """Run 49949083744 lost 73 claim-support judgments to a judge that reasoned through all of
    `JUDGE_MAX_TOKENS` and answered nothing; the level is asserted where the provider reads it."""
    from tests.tools.test_evaluation import recording_client

    bodies: list[dict[str, Any]] = []
    judges = claims.build_judges(client=recording_client(bodies), model="a-model")

    judged = cast(
        "claims.ClaimSupport",
        await judges.llm.agenerate("Classify the claims.", claims.ClaimSupport),
    )

    assert judged.claims == []
    assert [body["reasoning_effort"] for body in bodies] == [tier2.JUDGE_REASONING_EFFORT]
    assert [body["max_tokens"] for body in bodies] == [tier2.JUDGE_MAX_TOKENS]


class TestValidationGate:
    def _record(self, directory: Path, **overrides: Any) -> None:
        record = {
            "agreement": {"ar": {claims.CITATION_ALIGNMENT: 0.8, claims.CLAIM_SUPPORT: 0.75}},
            "judge_model": "m",
            "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
            "instruments": claims.INSTRUMENTS,
            "rater_kind": "human",
            **overrides,
        }
        (directory / claims.AGREEMENT_FILE).write_text(json.dumps(record), encoding="utf-8")

    def test_english_needs_no_validation(self, tmp_path: Path) -> None:
        assert claims.require_validated(tmp_path, ("en",), judge_model="m") == {}

    def test_arabic_is_refused_without_a_record(self, tmp_path: Path) -> None:
        with pytest.raises(claims.ClaimsNotValidatedError, match="No ar agreement"):
            claims.require_validated(tmp_path, ("en", "ar"), judge_model="m")

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"rater_kind": "ai"}, "not measured against a human rater"),
            ({"rater_kind": None}, "not measured against a human rater"),
            ({"agreement": {"ar": {claims.CITATION_ALIGNMENT: 0.8}}}, "claim_support agreement"),
            (
                {"agreement": {"ar": {claims.CITATION_ALIGNMENT: 0.69, claims.CLAIM_SUPPORT: 0.9}}},
                "citation_alignment agreement 0.69",
            ),
            ({"judge_model": "other"}, "re-run the validation"),
            ({"judge_reasoning_effort": "high"}, "re-run the validation"),
            ({"judge_reasoning_effort": None}, "re-run the validation"),
            ({"instruments": {**claims.INSTRUMENTS, "claim_support": "0" * 16}}, "re-run"),
        ],
    )
    def test_arabic_is_refused_on_a_low_foreign_or_non_human_record(
        self, tmp_path: Path, overrides: dict[str, Any], message: str
    ) -> None:
        self._record(tmp_path, **overrides)
        with pytest.raises(claims.ClaimsNotValidatedError, match=message):
            claims.require_validated(tmp_path, ("ar",), judge_model="m")

    def test_a_valid_human_record_opens_arabic(self, tmp_path: Path) -> None:
        self._record(tmp_path)
        assert claims.require_validated(tmp_path, ("ar",), judge_model="m") == {
            "ar": {claims.CITATION_ALIGNMENT: 0.8, claims.CLAIM_SUPPORT: 0.75}
        }

    def test_each_judgment_has_its_own_instrument(self) -> None:
        assert set(claims.INSTRUMENTS) == {claims.CITATION_ALIGNMENT, claims.CLAIM_SUPPORT}
        assert len(set(claims.INSTRUMENTS.values())) == 2


class TestAgreement:
    def test_proportion_and_kappa_against_hand_arithmetic(self) -> None:
        judge = {"a": "supported", "b": "supported", "c": "supported", "d": "unsupported"}
        rater = {"a": "supported", "b": "supported", "c": "unsupported", "d": "unsupported"}
        # Observed 3/4; chance (3·2 + 1·2) / 16 = 1/2; kappa (0.75 - 0.5) / 0.5 = 0.5.
        measured = evidence_judge.agreement(judge, rater)
        assert measured["agreement"] == 0.75 and measured["kappa"] == 0.5
        assert measured["degenerate"] is False

    def test_a_tied_judge_is_not_counted(self) -> None:
        measured = evidence_judge.agreement({"a": None, "b": "supported"}, {"a": "x", "b": "y"})
        assert measured["judgments"] == 1

    def test_claim_support_agrees_by_thirds(self) -> None:
        # Bands: 0.1→0, 0.5→1, 0.9→2, 0.7→2, 0.2→0, 0.4→1: a and c match, b does not.
        measured = evidence_judge.banded_agreement(
            {"a": 0.1, "b": 0.5, "c": 0.9}, {"a": 0.2, "b": 0.7, "c": 0.7}
        )
        assert measured["agreement"] == pytest.approx(0.6667)
        assert measured["mean_absolute_difference"] == pytest.approx(0.1667, abs=1e-4)

    def _evidence(
        self,
        directory: Path,
        citations_judged: dict[str, list[str]],
        citations_rated: dict[str, str],
        *,
        rater_kind: str | None = "human",
        answers_rated: dict[str, float] | None = None,
        **extra: Any,
    ) -> None:
        target = directory / "validation" / evidence_judge.EVIDENCE_DIR
        target.mkdir(parents=True)
        spread = [0.1, 0.5, 0.9]
        # Each answer's claims split so the judge scores it 0.1, 0.5 or 0.9, in turn.
        answers_judged = {
            f"ar-{i}": [
                ["supported"] * round(spread[i % 3] * 10)
                + ["uncited"] * round(10 - spread[i % 3] * 10)
            ]
            for i in range(9)
        }
        rated_answers = (
            answers_rated
            if answers_rated is not None
            else {f"ar-{i}": spread[i % 3] for i in range(9)}
        )
        (target / evidence_judge.JUDGE_VERDICTS).write_text(
            json.dumps(
                {
                    "judge_model": "m",
                    "judge_reasoning_effort": tier2.JUDGE_REASONING_EFFORT,
                    "instruments": claims.INSTRUMENTS,
                    "citations": citations_judged,
                    "answers": answers_judged,
                    **extra,
                }
            ),
            encoding="utf-8",
        )
        (target / evidence_judge.RATER_VERDICTS).write_text(
            json.dumps(
                {
                    "rater_kind": rater_kind,
                    "rater": "a person",
                    "citations": citations_rated,
                    "answers": rated_answers,
                }
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _nine_of_ten() -> tuple[dict[str, list[str]], dict[str, str]]:
        judged = {f"ar-{i}#1": ["supported"] * 3 for i in range(7)}
        judged |= {f"ar-{i}#1": ["unsupported"] * 3 for i in range(7, 10)}
        rated = {key: verdicts[0] for key, verdicts in judged.items()}
        rated["ar-0#1"] = "unsupported"
        return judged, rated

    def test_a_passing_human_agreement_is_written_beside_the_set(self, tmp_path: Path) -> None:
        self._evidence(tmp_path, *self._nine_of_ten())
        status, record = evidence_judge.agree(tmp_path)
        assert status == retrieval_eval.EXIT_OK
        assert record["agreement"] == {
            "ar": {claims.CITATION_ALIGNMENT: 0.9, claims.CLAIM_SUPPORT: 1.0}
        }
        written = json.loads((tmp_path / claims.AGREEMENT_FILE).read_text(encoding="utf-8"))
        assert written["instruments"] == claims.INSTRUMENTS and written["rater_kind"] == "human"
        assert written["judge_reasoning_effort"] == tier2.JUDGE_REASONING_EFFORT
        claims.require_validated(tmp_path, ("ar",), judge_model="m")

    def test_an_ai_rater_never_validates_however_well_it_agrees(self, tmp_path: Path) -> None:
        self._evidence(tmp_path, *self._nine_of_ten(), rater_kind="ai")
        status, record = evidence_judge.agree(tmp_path)
        assert status == retrieval_eval.EXIT_BREACH and record["agreement"] == {}
        assert record["refused"] == "the rater is not recorded as human"
        assert record["measurement"][claims.CITATION_ALIGNMENT]["agreement"] == 0.9
        assert not (tmp_path / claims.AGREEMENT_FILE).exists()

    def test_low_claim_support_agreement_validates_nothing(self, tmp_path: Path) -> None:
        self._evidence(
            tmp_path, *self._nine_of_ten(), answers_rated={f"ar-{i}": 0.0 for i in range(9)}
        )
        status, record = evidence_judge.agree(tmp_path)
        assert status == retrieval_eval.EXIT_BREACH and record["agreement"] == {}
        assert not (tmp_path / claims.AGREEMENT_FILE).exists()

    def test_a_degenerate_agreement_validates_nothing(self, tmp_path: Path) -> None:
        judged = {f"ar-{i}#1": ["supported"] * 3 for i in range(20)}
        self._evidence(tmp_path, judged, dict.fromkeys(judged, "supported"))
        status, record = evidence_judge.agree(tmp_path)
        assert status == retrieval_eval.EXIT_BREACH
        assert record["measurement"][claims.CITATION_ALIGNMENT]["degenerate"]
        assert not (tmp_path / claims.AGREEMENT_FILE).exists()

    def test_verdicts_from_other_instruments_or_not_scores_are_refused(
        self, tmp_path: Path
    ) -> None:
        self._evidence(tmp_path, {"a": ["supported"]}, {"a": "yes"})
        status, record = evidence_judge.agree(tmp_path)
        assert status == retrieval_eval.EXIT_UNRUNNABLE and "not scores" in record["error"]
        other = tmp_path / "other"
        self._evidence(other, {"a": ["supported"]}, {"a": "supported"}, instruments={})
        status, record = evidence_judge.agree(other)
        assert status == retrieval_eval.EXIT_UNRUNNABLE
        assert "other instruments" in record["error"]
        reasoned = tmp_path / "reasoned"
        self._evidence(
            reasoned, {"a": ["supported"]}, {"a": "supported"}, judge_reasoning_effort="high"
        )
        status, record = evidence_judge.agree(reasoned)
        assert status == retrieval_eval.EXIT_UNRUNNABLE
        assert "another reasoning level" in record["error"]
        third = tmp_path / "third"
        self._evidence(third, {"a": ["supported"]}, {"a": "supported"}, answers_rated={"ar-0": 1.5})
        status, record = evidence_judge.agree(third)
        assert status == retrieval_eval.EXIT_UNRUNNABLE and "ar-0" in record["error"]


class TestJudgeRun:
    @staticmethod
    def _gold(directory: Path) -> None:
        for name in (gold.CORPUS_FILE, gold.PAIRS_FILE, gold.MANIFEST_FILE):
            (directory / name).write_text((GOLD / name).read_text(encoding="utf-8"), "utf-8")
        (directory / tier2.ANSWERS_FILE).write_text(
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

    def _patch(
        self, monkeypatch: pytest.MonkeyPatch, support: tuple[str, ...]
    ) -> list[tier2.JudgeUsage]:
        class _Settings:
            inference_base_url = "https://provider.invalid"
            inference_model = "m"
            inference_api_key = "key"

        class _Client:
            def __init__(self, _inner: Any) -> None:
                self.client = object()
                self.usage = tier2.JudgeUsage(calls=6, input_tokens=900, output_tokens=30)

        class _Judges:
            async def verdicts(self, _unit: claims.Unit) -> tuple[str, ...]:
                return ("supported",) * claims.TRIALS

            async def support(self, answer: claims.Answer) -> tuple[tuple[str, ...], ...]:
                assert answer.cited == (PASSAGE_TWO,)
                return (support,) * claims.TRIALS

        recorded: list[tier2.JudgeUsage] = []

        async def _record(_settings: Any, usage: tier2.JudgeUsage) -> dict[str, object]:
            recorded.append(usage)
            return {"activity": "retrieval_eval_tier2"}

        monkeypatch.setattr(evidence_judge, "load_settings", lambda _env: _Settings())
        monkeypatch.setattr(clients, "model", lambda _settings: object())
        monkeypatch.setattr(tier2, "MeasuredClient", _Client)
        monkeypatch.setattr(claims, "build_judges", lambda **_kwargs: _Judges())
        monkeypatch.setattr(evidence_judge, "record_tier2_spend", _record)
        return recorded

    def test_judge_records_spend_and_gates_on_the_manifest(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._gold(tmp_path)
        recorded = self._patch(monkeypatch, ("supported",))
        status, payload = asyncio.run(evidence_judge.run_judge(tmp_path, ("en",)))
        assert status == retrieval_eval.EXIT_OK and payload["breaches"] == []
        english = payload["per_language"]["en"]
        assert english[claims.CITATION_ALIGNMENT]["mean"] == 1.0
        assert english[claims.CLAIM_SUPPORT]["mean"] == 1.0
        assert recorded and recorded[0].input_tokens == 900

    def test_a_breach_exits_one_and_still_records_spend(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._gold(tmp_path)
        recorded = self._patch(monkeypatch, ("supported", "uncited"))
        status, payload = asyncio.run(evidence_judge.run_judge(tmp_path, ("en",)))
        assert status == retrieval_eval.EXIT_BREACH
        assert payload["breaches"] == ["en.claim_support 0.5000 < 0.8000"]
        assert recorded

    def test_arabic_is_refused_at_the_command_line(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / tier2.ANSWERS_FILE).write_text("", encoding="utf-8")

        class _Settings:
            inference_model = "m"

        monkeypatch.setattr(evidence_judge, "load_settings", lambda _env: _Settings())
        status = evidence_judge.main(["judge", "--gold", str(tmp_path), "--language", "ar"])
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
