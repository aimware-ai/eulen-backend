"""§33.1 item 6's harness — the parts that can be asserted without a provider.

Same split as `test_launch_readiness.py`: the vendor round trips are what a founder runs by
hand and `OPERATIONS.md` §7 carries the commands, so what is covered here is the identity
rule, the measurement arithmetic, the scoping that keeps a half-answered baseline from
being averaged as though it were whole, and the validation gate's refusal.

**The scoping test is the one that matters most.** OpenAlex ran out of daily budget
part-way through the real run, and on a query it refused, `B_oa` silently collapses to `B` —
which would score a vendor as *unique beyond the baseline* for finding something the
baseline was never asked about. That is the failure mode most likely to produce a
confident, wrong answer, so it is pinned here rather than left to a code comment.
"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any, ClassVar

import pytest

from tools import paper_retrieval_comparison as harness
from tools import paper_retrieval_report as report


class _GraderSettings:
    """Only the two fields `grade_batch` reads."""

    inference_model = "model"
    inference_base_url = "https://provider.invalid"


async def _no_sleep(_seconds: float) -> None:
    """The backoff is real and tested elsewhere; three of them would only slow this down."""


class TestCanonicalIdentity:
    """§2 of the pre-registration: one key per work, in a fixed order of preference."""

    def test_doi_wins_and_is_normalised(self) -> None:
        assert harness.canonical_key(doi="https://doi.org/10.3390/NU15194279", pmid="123") == (
            "doi:10.3390/nu15194279"
        )

    def test_falls_through_the_declared_order(self) -> None:
        assert harness.canonical_key(pmid="31072562") == "pmid:31072562"
        assert harness.canonical_key(pmcid="pmc9977378") == "pmcid:PMC9977378"
        assert harness.canonical_key(arxiv="arXiv:2307.06435") == "arxiv:2307.06435"

    def test_a_work_with_nothing_has_no_key(self) -> None:
        assert harness.canonical_key() == ""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://doi.org/10.3390/nu15194279", "doi:10.3390/nu15194279"),
            ("https://arxiv.org/abs/2307.06435", "arxiv:2307.06435"),
            ("https://pmc.ncbi.nlm.nih.gov/articles/PMC9977378/", "pmcid:PMC9977378"),
        ],
    )
    def test_an_identifier_inside_a_url_is_an_identifier(self, url: str, expected: str) -> None:
        """A DOI-carrying link and a Crossref record for the same DOI are one work.

        Without this, two systems returning the same paper by different routes would each be
        credited with a unique find that neither made.
        """
        assert harness.key_from_url(url) == expected

    def test_an_opaque_url_falls_back_to_the_normalised_url(self) -> None:
        assert harness.key_from_url("https://example.org/a/b").startswith("url:")

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            # RFC 3986 ends the path at `?` or `#`, so a DOI in a path is ended by them too. The
            # reader that ran to the end of the string returned the query as part of the
            # identifier: a well-formed key for a work that does not exist, under which the work
            # that owned the DOI lost its own identity.
            ("https://doi.org/10.3390/nu15194279", "doi:10.3390/nu15194279"),
            ("https://doi.org/10.3390/nu15194279?utm_source=newsletter", "doi:10.3390/nu15194279"),
            ("https://doi.org/10.3390/nu15194279#sec2", "doi:10.3390/nu15194279"),
            # `%2F` is what a DOI's own slash looks like inside a link, and an undecoded reader
            # saw no identifier at all — so the same work arrived twice, once by DOI and once by
            # URL, and each system was credited with a unique find neither had made.
            ("https://doi.org/10.3390%2Fnu15194279", "doi:10.3390/nu15194279"),
            # A suffix may contain parentheses and angle brackets. Stopping at the first `)`
            # returned `10.1016/s0022-1694(97` — a different, well-formed, wrong identifier.
            ("https://doi.org/10.1016/S0022-1694(97)00119-4", "doi:10.1016/s0022-1694(97)00119-4"),
            (
                "https://doi.org/10.1002/(SICI)1099-0844(199912)17:4"
                "%3C297::AID-CBF837%3E3.0.CO;2-K",
                "doi:10.1002/(sici)1099-0844(199912)17:4<297::aid-cbf837>3.0.co;2-k",
            ),
            # A *balanced* closer is the identifier's; an unbalanced one is the sentence's.
            ("https://doi.org/10.1234/abcd).", "doi:10.1234/abcd"),
            ("https://doi.org/10.1234/a(b)", "doi:10.1234/a(b)"),
            # A landing page may name the DOI in a parameter rather than in its path, which is a
            # shape the recorded evidence holds (`…/viewdoc/summary?doi=…`).
            ("https://journal.example/article?doi=10.3390%2Fnu15194279", "doi:10.3390/nu15194279"),
            # A client-side-routed landing page carries the identifier in the fragment, and
            # reading it there is reading the work's own DOI. Eight such locators are in the
            # recorded evidence (`…/thesisDetails#10.…`), and refusing the fragment loses them.
            (
                "http://jsuese.scu.edu.cn/thesisDetails#10.15961/j.jsuese.201801441",
                "doi:10.15961/j.jsuese.201801441",
            ),
            # Decoded *after* the split, so an escaped delimiter stays a character of the
            # suffix instead of becoming the delimiter that ends it.
            ("https://doi.org/10.1234/a%3Fb", "doi:10.1234/a?b"),
            # A registrant code with no suffix identifies no work, where a DOI does; reading one
            # would key a landing page to the bare prefix every work from that publisher shares.
            ("https://doi.org/10.1234/.", "url:https://doi.org/10.1234/."),
        ],
    )
    def test_a_doi_inside_a_locator_is_read_by_the_rules_of_a_url(
        self, url: str, expected: str
    ) -> None:
        assert harness.key_from_url(url) == expected

    def test_two_identifiers_in_one_locator_are_ranked_as_the_registration_ranks_them(self) -> None:
        """§2 fixes one order — DOI, PMID, PMCID, arXiv — and `canonical_key` applies it.

        A locator carrying two of them was read here in a different order (DOI, arXiv, PMCID,
        PMID), so the work was keyed by the identifier the registered rule ranks lower and would
        not have met its own record for the same work.
        """
        doi_and_pmid = harness.key_from_url(
            "https://pubmed.ncbi.nlm.nih.gov/31072562/?doi=10.3390%2Fnu15194279"
        )
        pmid_and_arxiv = harness.key_from_url(
            "https://pubmed.ncbi.nlm.nih.gov/31072562/?arxiv=2307.06435"
        )

        assert doi_and_pmid == "doi:10.3390/nu15194279"
        assert pmid_and_arxiv == "pmid:31072562"


class TestDiagnosticQueryReduction:
    """The `OA_or` ceiling strips function words; it is not a query rewriter."""

    def test_arabic_function_words_are_dropped_and_content_kept(self) -> None:
        terms = harness.content_terms("ما الفرق بين داء السكري من النوع الأول والنوع الثاني")
        assert "ما" not in terms
        assert "من" not in terms
        assert "السكري" in terms

    def test_english_function_words_are_dropped(self) -> None:
        terms = harness.content_terms("what is the difference between type 1 and type 2 diabetes")
        assert "the" not in terms
        assert "diabetes" in terms

    def test_the_term_list_is_capped_so_the_filter_stays_a_url(self) -> None:
        assert (
            len(harness.content_terms(" ".join(f"term{i}" for i in range(40)))) == harness.OR_TERMS
        )


class TestStatistics:
    def test_a_paired_difference_of_zero_has_an_interval_containing_zero(self) -> None:
        rng = random.Random(harness.SEED)
        block = harness.paired([1.0, 2.0, 3.0], [1.0, 2.0, 3.0], rng)
        assert block["difference"] == 0.0
        assert block["low"] <= 0.0 <= block["high"]

    def test_a_constant_advantage_has_an_interval_excluding_zero(self) -> None:
        rng = random.Random(harness.SEED)
        block = harness.paired([2.0] * 30, [1.0] * 30, rng)
        assert block["difference"] == pytest.approx(1.0)
        assert block["low"] > 0.0

    def test_mcnemar_is_exact_on_the_discordant_pairs(self) -> None:
        assert harness.mcnemar([1, 1, 1], [1, 1, 1])["p_value"] == 1.0
        lopsided = harness.mcnemar([1] * 8 + [0], [0] * 8 + [0])
        assert lopsided["only_a"] == 8
        assert lopsided["only_b"] == 0
        assert lopsided["p_value"] < 0.01

    def test_percentile_is_defined_on_an_empty_series(self) -> None:
        assert harness.percentile([], 0.5) != harness.percentile([], 0.5)  # NaN


class TestBaselineScoping:
    """A baseline that was not asked may not be averaged as though it had answered."""

    LANGUAGE_OF: ClassVar[dict[str, str]] = {"en-01": "en", "en-02": "en", "ar-01": "ar"}
    ANSWERED: ClassVar[set[str]] = {"en-01"}

    def test_an_openalex_baseline_is_scoped_to_the_queries_openalex_answered(self) -> None:
        scoped = report.scope("B_oa", ["en-01", "en-02"], "en", self.LANGUAGE_OF, self.ANSWERED)
        assert scoped == ["en-01"]

    def test_every_other_arm_keeps_the_whole_language(self) -> None:
        for system in ("B", "E", "F"):
            scoped = report.scope(system, ["en-01", "en-02"], "en", self.LANGUAGE_OF, self.ANSWERED)
            assert scoped == ["en-01", "en-02"], system

    def test_a_language_openalex_never_answered_scopes_to_nothing(self) -> None:
        assert report.scope("B_oa", ["ar-01"], "ar", self.LANGUAGE_OF, self.ANSWERED) == []


class TestGradingText:
    """What the grader is shown, and that the field it came from is recorded with it."""

    @staticmethod
    def _work(**overrides: Any) -> harness.Work:
        base = {
            "key": "doi:10.1/x",
            "rank": 0,
            "title": "t",
            "abstract": "",
            "passage": "",
            "url": "",
            "doi": "",
            "authors": (),
            "year": None,
            "venue": "",
            "language": "",
        }
        return harness.Work(**{**base, **overrides})

    def test_an_abstract_is_preferred(self) -> None:
        text, field = harness.grading_text(self._work(abstract="a", passage="p"))
        assert (text, field) == ("a", "abstract")

    def test_a_passage_is_used_where_no_abstract_exists(self) -> None:
        assert harness.grading_text(self._work(passage="p"))[1] == "passage"

    def test_a_work_with_no_text_is_marked_rather_than_guessed(self) -> None:
        assert harness.grading_text(self._work()) == ("", "none")


class TestJudgeValidationGate:
    """§3.1 — an unvalidated Arabic grader is refused, never quietly assumed."""

    def test_a_missing_rater_file_refuses_rather_than_reporting_a_rate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(report, "RATER", tmp_path / "absent.json")
        result = report.judge_validation({})
        assert result["status"] == "not_performed"
        assert result["meets_floor"] is False

    def test_agreement_is_computed_on_the_binary_the_metrics_use(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three of four pairs agree on relevant/not-relevant; only two agree exactly.

        The floor is applied to the binary, because that is the judgment every metric in the
        report is built out of — a grader that says 3 where a human says 2 has not changed
        any number the decision reads.
        """
        rater = tmp_path / "rater.json"
        rater.write_text(
            json.dumps(
                {
                    "ratings": [
                        {"query_id": "ar-01", "key": "a", "grade": 3},
                        {"query_id": "ar-01", "key": "b", "grade": 2},
                        {"query_id": "ar-01", "key": "c", "grade": 0},
                        {"query_id": "ar-01", "key": "d", "grade": 3},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(report, "RATER", rater)
        judged = {
            ("ar-01", "a"): 3,  # exact, agrees
            ("ar-01", "b"): 3,  # band differs, binary agrees
            ("ar-01", "c"): 0,  # exact, agrees
            ("ar-01", "d"): 1,  # binary disagrees
        }
        result = report.judge_validation(judged)
        assert result["n"] == 4
        assert result["binary_agreement"] == pytest.approx(0.75)
        assert result["exact_band_agreement"] == pytest.approx(0.5)
        assert result["direction"] == {"judge_graded_higher": 1, "rater_graded_higher": 1}
        assert result["meets_floor"] is True

    def test_a_grader_below_the_floor_is_not_evidence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rater = tmp_path / "rater.json"
        rater.write_text(
            json.dumps(
                {"ratings": [{"query_id": "ar-01", "key": str(i), "grade": 3} for i in range(4)]}
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(report, "RATER", rater)
        judged = {("ar-01", str(i)): (3 if i == 0 else 0) for i in range(4)}
        result = report.judge_validation(judged)
        assert result["binary_agreement"] == pytest.approx(0.25)
        assert result["meets_floor"] is False

    def test_an_ungraded_pair_is_excluded_rather_than_scored_as_a_disagreement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rater = tmp_path / "rater.json"
        rater.write_text(
            json.dumps(
                {
                    "ratings": [
                        {"query_id": "ar-01", "key": "a", "grade": 3},
                        {"query_id": "ar-01", "key": "b", "grade": 3},
                    ]
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(report, "RATER", rater)
        result = report.judge_validation({("ar-01", "a"): 3, ("ar-01", "b"): -1})
        assert result["n"] == 1
        assert result["binary_agreement"] == pytest.approx(1.0)

    def test_a_rater_file_sharing_no_graded_pair_is_no_overlap_rather_than_a_rate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rater = tmp_path / "rater.json"
        rater.write_text(
            json.dumps({"ratings": [{"query_id": "ar-09", "key": "z", "grade": 3}]}),
            encoding="utf-8",
        )
        monkeypatch.setattr(report, "RATER", rater)

        assert report.judge_validation({("ar-01", "a"): 3}) == {
            "status": "no_overlap",
            "meets_floor": False,
            "n": 0,
        }


class TestReportInputs:
    """What the report reads before it computes anything."""

    def test_blank_lines_in_the_grades_file_are_not_grades(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        grades = tmp_path / "grades.jsonl"
        grades.write_text(
            "\n" + json.dumps({"query_id": "en-01", "key": "a", "grade": 2}) + "\n\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(report, "GRADES", grades)

        assert report.load_grades() == {("en-01", "a"): 2}

    def test_an_accessibility_pass_that_has_not_run_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(report, "ACCESSIBILITY", tmp_path / "absent.json")

        assert report.accessibility_block()["status"] == "not_run"

    def test_a_system_that_returned_no_works_has_no_metadata_line(self) -> None:
        assert "E" not in report.metadata_metrics({"E": []})


class TestSpendClassification:
    """§32.72 — this item's spend files under its own activity, like every other."""

    def test_the_activity_member_is_the_declared_one(self) -> None:
        from eulen.accounts.events.activity import Activity

        assert Activity.PAPER_RETRIEVAL_COMPARISON.value == "paper_retrieval_comparison"


class TestGradingSpendSurvivesRetries:
    """§32.72 — what the grader spent is what the provider answered, not what parsed.

    **The gap this pins.** `grade_batch` retries a reply it cannot parse, and a reply that
    arrives has already been generated and billed. Returning only the successful attempt's
    `usage` filed a batch that took three calls as having cost one, and a batch that never
    parsed as having cost nothing — both understating `paper_retrieval_comparison` by exactly
    the calls that went wrong.
    """

    class _Usage:
        def __init__(self, prompt: int, completion: int) -> None:
            self.prompt_tokens = prompt
            self.completion_tokens = completion
            self.prompt_tokens_details = None

    class _Response:
        def __init__(self, content: str, usage: Any) -> None:
            self.choices = [type("C", (), {"message": type("M", (), {"content": content})()})()]
            self.usage = usage

    class _Client:
        def __init__(self, replies: list[tuple[str | None, Any]]) -> None:
            self._replies = list(replies)
            self.chat = type("Chat", (), {"completions": self})()

        async def create(self, **_kwargs: Any) -> Any:
            content, usage = self._replies.pop(0)
            if content is None:
                raise RuntimeError("the provider refused")
            return TestGradingSpendSurvivesRetries._Response(content, usage)

    _QUERY: ClassVar[dict[str, str]] = {"id": "q1", "language": "en", "text": "t"}

    def _work(self) -> harness.Work:
        return TestGradingText._work(title="a title", abstract="an abstract")

    def test_a_reply_that_did_not_parse_is_still_counted(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        client = self._Client(
            [
                ("not json at all", self._Usage(100, 10)),
                ('{"grades": [{"i": 0, "g": 3}]}', self._Usage(100, 12)),
            ]
        )

        grades, usage = asyncio.run(
            harness.grade_batch(client, _GraderSettings(), self._QUERY, [self._work()])
        )

        assert grades == [3]
        # Both calls, not just the one that parsed.
        assert (usage.input_tokens, usage.output_tokens) == (200, 22)

    def test_a_batch_that_never_parsed_reports_what_it_spent(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        client = self._Client([("junk", self._Usage(100, 10))] * 3)

        grades, usage = asyncio.run(
            harness.grade_batch(client, _GraderSettings(), self._QUERY, [self._work()])
        )

        assert grades == [-1]
        assert (usage.input_tokens, usage.output_tokens) == (300, 30)

    def test_a_batch_the_provider_never_answered_reports_nothing(self, monkeypatch: Any) -> None:
        """`None` now means the narrower fact it always should have: no call was billed."""
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        client = self._Client([(None, None)] * 3)

        grades, usage = asyncio.run(
            harness.grade_batch(client, _GraderSettings(), self._QUERY, [self._work()])
        )

        assert grades == [-1]
        assert usage is None

    def test_a_cached_prefix_is_not_billed_twice(self, monkeypatch: Any) -> None:
        """§25.2's `input_tokens` is the uncached remainder, so the two must not be added."""
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        usage_block = self._Usage(1000, 10)
        usage_block.prompt_tokens_details = type("D", (), {"cached_tokens": 600})()
        client = self._Client([('{"grades": [{"i": 0, "g": 2}]}', usage_block)])

        _grades, usage = asyncio.run(
            harness.grade_batch(client, _GraderSettings(), self._QUERY, [self._work()])
        )

        assert (usage.input_tokens, usage.cached_input_tokens) == (400, 600)
