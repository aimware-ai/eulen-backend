"""§29.2's non-optional test: a fabricated quote is caught and never reaches a student
(§10.12, §32.38).

**A prompt cannot guarantee a citation; a substring check can.** Every assertion here is
about that check being real — that it accepts what the document says, refuses what it does
not, refuses a page the passage did not come from, and refuses an invented passage number.

The one that matters most is `test_a_fabricated_quote_is_refused`. If it ever passes for
the wrong reason — a normalisation widened into a fuzzy match, a regex that stopped
matching so nothing was checked — the guarantee is gone while the code still looks like it
holds one, which is why the same fixture is also asserted to *pass* on the true quote.
"""

from __future__ import annotations

import difflib
import time
import uuid

import pytest

from eulen.knowledge import citations
from eulen.knowledge import text as text_tools
from eulen.knowledge.citations import Verdict
from eulen.knowledge.passages import Passage

CHUNK_ID = uuid.UUID("11111111-1111-5111-8111-111111111111")

BODY = (
    "Mitosis is the process by which a eukaryotic cell separates the chromosomes in its "
    "nucleus into two identical sets in two nuclei. It is generally followed by "
    "cytokinesis, which divides the cytoplasm."
)

ARABIC_BODY = "الانقسام المتساوي هو العملية التي تفصل بها الخلية الكروموسومات إلى مجموعتين."


def passage(page: int | None = 41) -> Passage:
    return Passage(
        chunk_id=CHUNK_ID,
        document_id=uuid.uuid4(),
        document_title="Introduction to Cell Biology",
        text=BODY,
        disclosure="course material",
        score=1.0,
        page=page,
    )


def chunks(page: int | None = 41, body: str = BODY) -> dict[uuid.UUID, tuple[str, int | None]]:
    return {CHUNK_ID: (body, page)}


# --------------------------------------------------------------------- extraction ---


def test_a_quotation_with_no_marker_is_not_a_citation() -> None:
    """A term in scare quotes is not a claim about a source.

    Checked because the alternative — treating every quoted string as a citation — would
    fail verification on the student's own words quoted back to them, and send the turn
    into a regeneration Eulen pays for (§18.9 Group B) over nothing.
    """
    assert citations.extract('She called it "mitosis" in the lecture.') == ()


def test_both_bracket_forms_parse() -> None:
    found = citations.extract(
        'One "is generally followed by" [1] and "two identical sets" [1, p. 41].'
    )

    assert [entry.index for entry in found] == [1, 1]
    assert [entry.page for entry in found] == [None, 41]


def test_a_page_range_is_one_citation() -> None:
    [found] = citations.extract('One "is generally followed by" [1, pp. 41–42].')

    assert (found.index, found.page, found.page_end) == (1, 41, 42)


def test_a_run_is_one_citation_per_source() -> None:
    found = citations.extract('One "is generally followed by" [1]–[3].')

    assert [entry.index for entry in found] == [1, 2, 3]
    assert len({entry.span for entry in found}) == 1


@pytest.mark.parametrize(
    "answer",
    [
        "It says “is generally followed by” [1].",
        "It says «is generally followed by» [1].",
        'It says "is generally followed by" [1، ص 41].',
    ],
)
def test_arabic_and_typeset_quotation_marks_parse(answer: str) -> None:
    """§22.1 makes Arabic equal, and a parser that only knew `"` would read a correctly
    cited Arabic answer as having no citations at all — the failure that looks like
    success, because nothing to verify means nothing fails."""
    assert citations.extract(answer)


# ------------------------------------------------------------------- verification ---


def test_a_true_quote_verifies_with_its_page() -> None:
    verification = citations.verify(
        'The text says "is generally followed by" [1, p. 41].', [passage()], chunks()
    )

    assert verification.passed
    assert verification.citations[0].chunk_id == CHUNK_ID
    assert verification.citations[0].char_start >= 0


def test_a_fabricated_quote_is_refused() -> None:
    """§29.2's named test. The words are plausible and are not in the document."""
    verification = citations.verify(
        'The text says "mitosis requires exactly four hours" [1].', [passage()], chunks()
    )

    assert not verification.passed
    assert verification.violations[0].verdict is Verdict.QUOTE_NOT_FOUND


@pytest.mark.parametrize("marker", ["[1, pp. 41–42]", "[1, pp. 41-42]", "[1, pages 41 to 42]"])
def test_a_chunk_page_inside_a_cited_range_verifies(marker: str) -> None:
    assert citations.verify(
        f'The text says "is generally followed by" {marker}.', [passage()], chunks()
    ).passed


def test_a_chunk_page_outside_a_cited_range_is_a_page_mismatch() -> None:
    verification = citations.verify(
        'The text says "is generally followed by" [1, pp. 42–43].', [passage()], chunks()
    )

    assert not verification.passed
    assert verification.violations[0].verdict is Verdict.PAGE_MISMATCH


def test_a_fabricated_quote_in_a_page_range_is_refused_and_removed() -> None:
    """The fail-closed case the grammar used to skip: a range is a page claim, and the
    quotation in it is checked before the answer is released."""
    answer = 'The text says "mitosis requires exactly four hours" [1, pp. 41–42].'

    verification = citations.verify(answer, [passage()], chunks())

    assert not verification.passed
    assert verification.violations[0].verdict is Verdict.QUOTE_NOT_FOUND
    stripped = citations.strip_all(answer)
    assert "[" not in stripped
    assert "mitosis requires exactly four hours" in stripped


def test_a_run_is_checked_source_by_source() -> None:
    other_id = uuid.uuid4()
    other = Passage(
        chunk_id=other_id,
        document_id=uuid.uuid4(),
        document_title="Genetics Today",
        text="Cells rest before dividing.",
        disclosure="course material",
        score=1.0,
        page=42,
    )
    answer = 'It "is generally followed by" [1]–[2].'

    verification = citations.verify(
        answer, [passage(), other], {CHUNK_ID: (BODY, 41), other_id: (other.text, 42)}
    )

    assert [citation.index for citation in verification.citations] == [1, 2]
    assert [citation.verdict for citation in verification.citations] == [
        Verdict.VERIFIED,
        Verdict.QUOTE_NOT_FOUND,
    ]
    assert citations.strip_all(answer) == 'It "is generally followed by".'


def test_a_run_verifies_when_every_source_holds_the_quote() -> None:
    other_id = uuid.uuid4()
    other = Passage(
        chunk_id=other_id,
        document_id=uuid.uuid4(),
        document_title="Genetics Today",
        text=BODY,
        disclosure="course material",
        score=1.0,
        page=42,
    )
    answer = 'It "is generally followed by" [1]–[2].'

    verification = citations.verify(
        answer, [passage(), other], {CHUNK_ID: (BODY, 41), other_id: (BODY, 42)}
    )

    assert verification.passed
    assert [citation.index for citation in verification.citations] == [1, 2]
    assert citations.strip_bare(answer, [passage(), other]) == answer


@pytest.mark.parametrize(
    "marker",
    [
        "[1, ch. 3]",
        "[1, p. 41, 42]",
        "[1, § 3]",
        "[1, see the discussion of mitochondrial membranes in chapter 3]",
        "[1, 2]",
        "[1، 2]",
        "[1; 2]",
        "[1–3]",
        "[1 and 2]",
        "[1 و2]",
        "[1 (p. 41)]",
        "[1]–[200]",
        "[3]–[1]",
        "[1, p. 41414141414]",
        "[1. p. 41]",
        "[0]",
        "[01]",
        "[1a]",
    ],
)
def test_a_numeric_marker_the_grammar_cannot_read_is_refused(marker: str) -> None:
    """A citation claim nothing can parse is a violation, never prose: otherwise
    `Verification.passed` is true precisely because the answer was not understood."""
    answer = f'The text says "is generally followed by" {marker}.'

    verification = citations.verify(answer, [passage()], chunks())

    assert not verification.passed
    assert verification.violations[0].verdict is Verdict.UNPARSEABLE_MARKER
    assert citations.strip_all(answer) == 'The text says "is generally followed by".'


@pytest.mark.parametrize(
    "answer",
    [
        'The review says "[12] showed that it divides" and moves on.',
        'It is debated ("[12] showed that it divides").',
        'Another view—"[12] showed that it divides"—is older.',
    ],
)
def test_a_quotation_that_opens_with_the_sources_own_number_is_not_a_claim(answer: str) -> None:
    """The mark in front of that number opens the quotation; only one that closes a quotation
    has a citation after it."""
    assert citations.verify(answer, [passage()], chunks()).passed


@pytest.mark.parametrize("quoted", ['" is generally followed by"', '“is generally followed by"'])
def test_a_quotation_with_an_untidy_mark_is_still_checked(quoted: str) -> None:
    assert citations.verify(f"It {quoted} [1].", [passage()], chunks()).passed
    assert not citations.verify(
        f"It {quoted.replace('followed', 'caused')} [1].", [passage()], chunks()
    ).passed


def test_an_inch_mark_closes_no_quotation() -> None:
    answer = 'The 5" [1] pipe "is generally followed by" [1] a bend.'

    assert citations.verify(answer, [passage()], chunks()).passed
    assert citations.strip_bare(answer, [passage()]) == answer.replace('5" [1]', '5"')


@pytest.mark.parametrize("marker", ["1.", "-", "* 2)"])
def test_code_in_a_list_hides_no_citation_after_it(marker: str) -> None:
    """Behind its list marker the opening fence was missed, the closing one was read as an
    opening, and everything after it passed unchecked."""
    answer = (
        f'{marker} ```python\n   x = [1]\n\n   y = 2\n   ```\n\nIt says "an invented span" [1].'
    )

    assert not citations.verify(answer, [passage()], chunks()).passed
    assert citations.strip_all(answer) == answer.replace('" [1]', '"')


def test_an_editorial_bracket_after_a_quotation_is_not_a_citation_claim() -> None:
    assert citations.verify('It "matters" [sic].', [passage()], chunks()).passed


@pytest.mark.parametrize(
    ("answer", "body"),
    [
        ('It says "cells divide "every day" in two nuclei" [1].', BODY),
        ('It says "all cells are "immortal"." [1]', BODY),
        ('يقول النص "تنقسم "كل خلية" إلى مجموعتين" [1].', ARABIC_BODY),
        ('It says "cells(see "mitosis")" [1].', BODY),
    ],
)
def test_a_quotation_holding_a_quotation_is_checked_whole(answer: str, body: str) -> None:
    """Read from its last pair of marks, each is a few words, or a full stop, the passage does
    hold, and the invented words in front of them pass as quoted."""
    verification = citations.verify(answer, [passage()], chunks(body=body))

    assert not verification.passed
    assert "[1]" not in citations.strip_all(answer)


def test_a_true_quotation_holding_a_quotation_verifies() -> None:
    body = 'It is the "fight or flight" response, a "stress" reaction.'
    answer = 'The body has "the "fight or flight" response, a "stress" reaction" [1].'

    verification = citations.verify(answer, [passage()], chunks(body=body))

    assert verification.passed
    cited = verification.citations[0]
    assert body[cited.char_start : cited.char_end] == cited.quote
    assert citations.strip_bare(answer, [passage()]) == answer


def test_a_paraphrase_presented_as_a_quotation_is_refused() -> None:
    """The subtler half of the same failure: true in substance, not in words.

    §10.12 specifies a **literal** substring, and this is what that costs and buys — a
    correct paraphrase in quotation marks is refused, because a citation asserts the
    document said these words.
    """
    verification = citations.verify(
        'The text says "usually followed by" [1].', [passage()], chunks()
    )

    assert verification.violations[0].verdict is Verdict.QUOTE_NOT_FOUND


def test_a_wrong_page_is_refused_even_when_the_quote_is_real() -> None:
    """§10.12 check 2. A student following the citation lands on the wrong page."""
    verification = citations.verify(
        'The text says "is generally followed by" [1, p. 12].', [passage(page=41)], chunks(41)
    )

    assert verification.violations[0].verdict is Verdict.PAGE_MISMATCH


def test_an_invented_passage_number_is_refused() -> None:
    """The failure a substring check alone could never catch: there is nothing to check
    against, so a citation to a passage that was never retrieved has to be refused by the
    numbering rather than by the text."""
    verification = citations.verify(
        'The text says "is generally followed by" [7].', [passage()], chunks()
    )

    assert verification.violations[0].verdict is Verdict.UNKNOWN_PASSAGE


def test_a_chunk_missing_from_the_corpus_is_refused_rather_than_assumed() -> None:
    """Unverifiable is not verified.

    A chunk deleted between assembly and verification would otherwise default to passing,
    which is a silent hole in the guarantee that only opens under a race.
    """
    verification = citations.verify(
        'The text says "is generally followed by" [1].', [passage()], {}
    )

    assert verification.violations[0].verdict is Verdict.QUOTE_NOT_FOUND


def test_a_line_break_inside_the_source_does_not_defeat_a_true_quote() -> None:
    """The one normalisation §10.12 permits, and why it is not a loophole.

    Chunking replaces a line break inside a sentence with a space; a model quoting what it
    read reproduces the space. Both are the same string by every standard except bytes, and
    failing here would spend a whole regenerated answer on an encoding.
    """
    verification = citations.verify(
        'The text says "separates the chromosomes" [1].',
        [passage()],
        {CHUNK_ID: (BODY.replace("separates the chromosomes", "separates the\n  chromosomes"), 41)},
    )

    assert verification.passed


def test_an_arabic_quote_verifies_against_arabic_source() -> None:
    """§22.1: the guarantee holds in both languages or it holds in neither."""
    quote = "العملية التي تفصل بها الخلية"
    verification = citations.verify(
        f'النص يقول "{quote}" [1].',
        [
            Passage(
                chunk_id=CHUNK_ID,
                document_id=uuid.uuid4(),
                document_title="مقدمة في علم الأحياء",
                text=ARABIC_BODY,
                disclosure="course material",
                score=1.0,
                page=7,
            )
        ],
        chunks(7, ARABIC_BODY),
    )

    assert verification.passed


def test_an_empty_quotation_never_verifies() -> None:
    """`""` is a substring of every chunk in the corpus, which is the cheapest possible way
    to defeat §10.12 — so the empty needle is refused before the search runs."""

    assert text_tools.contains(BODY, "") == -1


def test_a_quotation_blank_once_compared_never_verifies() -> None:
    """Spaces, or marks that render as nothing, compare as `""`: the same hole by another way in."""
    for blank in ("   ", "\u200b\u200f"):
        assert text_tools.contains(BODY, blank) == -1
        assert not citations.verify(f'"{blank}" [1]', [passage()], chunks()).passed


# ---------------------------------------------------------------------- stripping ---


def test_stripping_removes_the_marker_and_keeps_the_words() -> None:
    """§10.12 strips the offending *citation*, not the sentence.

    The model may well have written something true and attributed it wrongly; deleting the
    claim would be Eulen editing an answer rather than correcting a reference.
    """
    answer = 'It says "a fabricated span" [1] and continues.'

    assert citations.strip_all(answer) == 'It says "a fabricated span" and continues.'


def test_stripping_several_citations_leaves_the_earlier_ones_intact() -> None:
    answer = 'First "one" [1], then "two" [2], then "three" [3].'

    assert citations.strip_all(answer) == 'First "one", then "two", then "three".'


@pytest.mark.parametrize(
    "answer",
    [
        # Mathematics and statistics.
        "Let f be continuous on [0, 1]. Then f attains its maximum on [0, 1].",
        'The "unit interval" [0, 1] is closed, and so is [1, 3].',
        "الفترة [0، 1] مغلقة، وكذلك [2، 5].",
        "A hazard ratio of 0.72 [0.61, 0.85], or 2.3 (95% CI [1.4, 3.2], p < .05).",
        "| A | 2.1 [1.4, 3.2] |",
        "كانت النسبة 0.72 [95% CI 0.61–0.85].",
        "Sort the list [3, 1, 2] to get [1, 2, 3].",
        r"Take \(x[1] + x[2]\), then $$\int_{[0, 1]} f\,dx$$ and \[ a \\[4pt] [1] \].",
        # Years, counts and labels.
        'The Act of [2019] followed Paris [1889]; "To be, or not to be" [3:1] is a scene.',
        '"Explain osmosis" [2 marks]',
        "«عرّف الخاصية الأسموزية» [4 درجات].",
        "[18F]FDG, [4Fe-4S] clusters and [6]-gingerol.",
        "Read [2](https://example.org/a) for more.",
        "Swap a[1] with b[2] and A[1, 2] in the array.",
        # Code, closed or cut short.
        "Take `items[2]`, then data[0], f(x)[3] and items[2].",
        'Print `f"{a}" [1]` here.',
        "> ~~~\n> x = [1]\n> ~~~\nThen rest.",
        '1. Run:\n    ```python\n    print("Python"[1], "a" [2])\n\n    return [1]',
    ],
)
def test_a_bracket_that_names_no_passage_is_the_answers_own(answer: str) -> None:
    """An interval, a measurement or a line of code is not checked, and is never taken out."""
    assert citations.extract(answer) == ()
    assert citations.verify(answer, [passage()], chunks()).passed
    assert citations.strip_bare(answer, [passage()]) == answer
    assert citations.strip_all(answer) == answer


def test_code_and_formulas_beside_a_citation_are_left_alone() -> None:
    code = (
        '```python\nprint("Python"[0], "Python"[1:2])\nx = f"{a}" [1]\n'
        're.sub("a", "[0-9]+", s)\nre.split("b", "[1, 2]")\n```'
    )
    answer = f'Mitosis "is generally followed by" [1] cytokinesis [2], on [0, 1]:\n\n{code}'

    verification = citations.verify(answer, [passage()], chunks())

    assert verification.passed
    assert len(verification.citations) == 1
    assert citations.strip_bare(answer, [passage()]) == answer.replace(" [2]", "")
    assert citations.strip_all(answer) == answer.replace(" [2]", "").replace(" [1] c", " c")


@pytest.mark.parametrize(
    "unit",
    ["\\(", "\\[", "$$ ", '"a ', "“", "«a", "`a ``", "[1, p. 1", '"a" [1, ', '"a" [1]–[64] '],
)
def test_a_long_answer_of_unfinished_marks_is_read_in_one_pass(unit: str) -> None:
    """A model repeats what it is asked to, and an answer is read on the event loop: a walk that
    starts over at every mark held it for minutes."""
    answer = unit * (60_000 // len(unit))
    started = time.thread_time()

    citations.verify(answer, [passage()], chunks())
    citations.strip_bare(answer, [passage()])

    assert time.thread_time() - started < 10


class TestBareMarkers:
    """A number with no quotation in front of it names a passage and shows nothing in it that
    can be checked (`EULEN_UX_BLUEPRINT.md` §6.2: "not a bare citation number"). Founder
    decision 2026-10-23: none reaches a student."""

    def test_a_number_after_a_paraphrase_goes_and_the_words_stay(self) -> None:
        assert citations.strip_bare("Cells divide into two [1]. Then they rest.") == (
            "Cells divide into two. Then they rest."
        )

    def test_a_quoted_citation_keeps_its_number(self) -> None:
        answer = 'It "divides the nucleus" [1], and the cell then rests [2].'

        assert (
            citations.strip_bare(answer) == 'It "divides the nucleus" [1], and the cell then rests.'
        )

    @pytest.mark.parametrize(
        ("answer", "released"),
        [
            # A page or another locator.
            ("Mitosis [2, p. 14] ends.", "Mitosis ends."),
            ("الانقسام [1، ص 3] ينتهي.", "الانقسام ينتهي."),
            ("Mitosis [1, ch. 3] ends [2, § 4].", "Mitosis ends."),
            (
                "Cells rest [1, see the discussion of membranes in the third chapter].",
                "Cells rest.",
            ),
            # Several side by side, and what joins them.
            ("The cell divides [2][3].", "The cell divides."),
            ("Cells rest [1], [3]. They divide [1]–[3].", "Cells rest. They divide."),
            ("Cells rest [1] and [2, p. 4], and divide.", "Cells rest, and divide."),
            ("المقطعان [1] و[2] عن الخلية [3]، و[4].", "المقطعان عن الخلية."),
            ("Both agree (see [6][7]).", "Both agree (see)."),
            ("Two abstracts ([2] and [3]) agree ([4]).", "Two abstracts agree."),
            ("يتفق المقطعان ([1] و[2]) على ذلك.", "يتفق المقطعان على ذلك."),
            ('It "divides the nucleus" [1][3], [4].', 'It "divides the nucleus" [1].'),
            # Written without the space, which only an answer with code uses for an index.
            (
                "Many samples[4] of 1987[2], in mice (n = 9)[3].",
                "Many samples of 1987, in mice (n = 9).",
            ),
            ("تنقسم الخلية[2] ثم تستريح[٣].", "تنقسم الخلية ثم تستريح."),
            ("تطبع `x[1]` العنصر الثاني[2].", "تطبع `x[1]` العنصر الثاني."),
            (r"In kidney cells[2], \(x > 1\).", r"In kidney cells, \(x > 1\)."),
            (
                "Kidney cells[2] divide.\n\n```mermaid\nflowchart TD\n    A[1] --> B[2]\n```",
                "Kidney cells divide.\n\n```mermaid\nflowchart TD\n    A[1] --> B[2]\n```",
            ),
        ],
    )
    def test_every_form_of_a_number_goes_and_the_words_stay(
        self, answer: str, released: str
    ) -> None:
        assert citations.strip_bare(answer) == released

    @pytest.mark.parametrize(
        ("answer", "released"),
        [
            ("Cells divide [1, 2]. They rest [2–4].", "Cells divide. They rest."),
            ("Cells divide [1,3], then rest [2][3; 4].", "Cells divide, then rest."),
            ("Both agree ([1 and 2]).", "Both agree."),
            ("تنقسم الخلية [1، 3، 4]. ثم تستريح [2 و3].", "تنقسم الخلية. ثم تستريح."),
        ],
    )
    def test_several_numbers_in_one_bracket_go_where_each_is_a_passage(
        self, answer: str, released: str
    ) -> None:
        assert citations.strip_bare(answer, [passage()] * 4) == released
        assert citations.strip_all(answer, [passage()] * 4) == released

    @pytest.mark.parametrize(
        "answer",
        [
            "f is continuous on [1, 3], with range [2, 4].",
            "Take x ∈ [1, 3] and I = [2, 4].",
            "The 95% CI [1, 4] is wide.",
            "الدالة متصلة على [1، 3] وعلى الفترة [2، 4].",
            "Sort the list [3, 1, 2].",
            "The interval holds [2, 5] and [1.4, 3.2].",
        ],
    )
    def test_an_interval_or_a_list_stays(self, answer: str) -> None:
        assert citations.strip_bare(answer, [passage()] * 4) == answer
        assert citations.strip_all(answer, [passage()] * 4) == answer

    def test_a_number_inside_a_cited_quotation_is_the_sources_own(self) -> None:
        for marker in ("[1]", "[1]–[2]"):
            answer = f'Both state "Metformin lowers glucose [12] in most patients" {marker}.'

            assert citations.strip_bare(answer) == answer

    def test_an_index_in_code_or_after_a_word_is_not_a_marker(self) -> None:
        answer = "Use `items[2]` here, then data[0]:\n```\nreturn [1]\n```\nand f(x)[3]."

        assert citations.strip_bare(answer) == answer

    def test_a_line_break_before_a_marker_is_kept(self) -> None:
        assert citations.strip_bare("A claim.\n[1] Next line.") == "A claim.\n Next line."

    def test_a_number_written_as_a_link_goes_with_its_address(self) -> None:
        said = "It grew [[2]](https://example.org/a_(b)), as [the study [3]](https://e.org) says."
        assert citations.strip_bare(said) == "It grew, as [the study](https://e.org) says."

        quoted = 'It says "a fabricated span" [1](https://example.org/a), then stops.'
        assert citations.strip_all(quoted) == 'It says "a fabricated span", then stops.'
        assert "(Smith)" in citations.strip_all('"A fabricated span" [1](Smith), then stops.')

    def test_a_marker_that_never_ends_is_read_at_once(self) -> None:
        answer = 'It says "a quote" [1' + " " * 20_000
        started = time.thread_time()

        assert citations.strip_all(answer) == answer
        assert time.thread_time() - started < 1

    def test_strip_all_removes_bare_markers_too(self) -> None:
        """Its contract is every marker; a bare one surviving it would be a number the
        student sees on an answer released uncited."""
        answer = 'A claim [3], and "a quote" [1].'

        assert "[" not in citations.strip_all(answer)
        assert '"a quote"' in citations.strip_all(answer)


class TestReferenceLabels:
    """A numbered reference list keeps the numbers it can prove (founder decision 2026-11-13,
    §32.112): a label survives where it starts its line, a verified quotation carries its number,
    and the line names that passage's title. Anything less is a bare marker and goes."""

    QUOTED = 'Mitosis "separates the chromosomes in its nucleus" [1].'

    def test_a_proved_label_stays_and_the_style_may_recase_the_title(self) -> None:
        answer = f'{self.QUOTED}\n\nReferences\n[1] "Introduction to cell biology," p. 41.'

        assert citations.strip_bare(answer, [passage()]) == answer

    @pytest.mark.parametrize(
        "marker", ["- ", "* ", "+ ", "1. ", "12) ", "  - ", "\t* ", "    3. ", "-   "]
    )
    def test_a_proved_label_behind_a_list_marker_stays(self, marker: str) -> None:
        """A reference list is as often written as a list — the IEEE instruction's own examples
        are bullets — and every such label was removed as a bare marker."""
        answer = f'{self.QUOTED}\n\nReferences\n{marker}[1] "Introduction to cell biology," p. 41.'

        assert citations.strip_bare(answer, [passage()]) == answer

    @pytest.mark.parametrize("marker", ["- ", "1. "])
    def test_a_list_marker_proves_nothing_by_itself(self, marker: str) -> None:
        """Behind a marker or at the margin, the label still needs its quotation and its title."""
        unquoted = f"{self.QUOTED}\n{marker}[2] Introduction to Cell Biology."
        unnamed = f"{self.QUOTED}\n{marker}[1] Cells then rest before dividing again."

        assert citations.strip_bare(unquoted, [passage()]) == (
            f"{self.QUOTED}\n{marker.rstrip()} Introduction to Cell Biology."
        )
        assert citations.strip_bare(unnamed, [passage()]) == (
            f"{self.QUOTED}\n{marker.rstrip()} Cells then rest before dividing again."
        )

    @pytest.mark.parametrize("lead", ["> ", "a) ", "-", "1.", "— ", "See "])
    def test_only_a_list_marker_may_stand_in_front_of_a_label(self, lead: str) -> None:
        answer = f"{self.QUOTED}\n{lead}[1] Introduction to Cell Biology."

        assert "[1] Introduction" not in citations.strip_bare(answer, [passage()])

    def test_a_label_no_quotation_carries_goes(self) -> None:
        other = Passage(
            chunk_id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_title="Genetics Today",
            text="Genes are inherited.",
            disclosure="web page",
            score=0.5,
        )
        answer = f"{self.QUOTED}\n[1] Introduction to Cell Biology.\n[2] Genetics Today."

        assert citations.strip_bare(answer, [passage(), other]) == (
            f"{self.QUOTED}\n[1] Introduction to Cell Biology.\n Genetics Today."
        )

    def test_a_line_that_does_not_name_the_passage_keeps_no_number(self) -> None:
        """A paragraph that opens with a number is a claim, not that passage's entry."""
        answer = f"{self.QUOTED}\n[1] Cells then rest before dividing again."

        assert citations.strip_bare(answer, [passage()]) == (
            f"{self.QUOTED}\n Cells then rest before dividing again."
        )

    def test_a_number_inside_a_sentence_goes_even_beside_the_title(self) -> None:
        answer = f"{self.QUOTED} See [1] Introduction to Cell Biology."

        assert citations.strip_bare(answer, [passage()]) == (
            f"{self.QUOTED} See Introduction to Cell Biology."
        )

    def test_without_the_material_no_label_survives(self) -> None:
        """An answer released uncited (`strip_all`) is given none, and carries no number at all."""
        answer = f"{self.QUOTED}\n[1] Introduction to Cell Biology."

        assert citations.strip_bare(answer) == f"{self.QUOTED}\n Introduction to Cell Biology."
        assert "[" not in citations.strip_all(answer)

    def test_an_arabic_entry_keeps_its_label(self) -> None:
        arabic = Passage(
            chunk_id=CHUNK_ID,
            document_id=uuid.uuid4(),
            document_title="مقدمة في علم الخلية",
            text=ARABIC_BODY,
            disclosure="مادة المقرر",
            score=1.0,
        )
        answer = "«تفصل بها الخلية الكروموسومات» [1].\nالمراجع\n[1] «مقدمة في علم الخلية»."

        assert citations.strip_bare(answer, [arabic]) == answer

    def test_an_entry_ending_in_a_quoted_title_does_not_cite_the_next_entry(self) -> None:
        """Read across the line break, `"...cell biology."` and the next line's `[2]` would be a
        quotation cited to passage 2: a failed check, and in the end an uncited answer."""
        answer = '[1] "Introduction to cell biology."\n[2] "Genetics today."'

        assert citations.extract(answer) == ()
        assert citations.extract('"the exact words"\n[2]') == ()
        assert citations.extract('"the exact words" \t[2]')[0].index == 2


def test_an_answer_with_no_citations_passes() -> None:
    """Not a loophole: §10.12's terminal degradation *is* an explicitly uncited answer, so
    treating "no citations" as a failure would make the fallback unreachable."""
    assert citations.verify("Nothing is quoted here.", [passage()], chunks()).passed


def test_an_answer_released_uncited_keeps_only_its_failed_citations() -> None:
    """The failures stay for the failure rate; a span that verified goes with its marker, so
    no source is shown for a claim the answer no longer attributes."""
    passed = citations.Citation(quote="separates", index=1, page=None, span=(0, 10))
    failed = citations.Citation(
        quote="invented", index=2, page=None, span=(11, 20), verdict=Verdict.QUOTE_NOT_FOUND
    )
    unknown = citations.Citation(
        quote="", index=9, page=None, span=(21, 24), verdict=Verdict.UNKNOWN_PASSAGE
    )

    assert citations.withdrawn((passed, failed, unknown)) == (failed, unknown)
    assert citations.withdrawn(()) == ()


def _failed(
    quote: str, index: int, verdict: citations.Verdict, page: int | None = None
) -> citations.Citation:
    return citations.Citation(quote, index, page, (0, 0), verdict=verdict)


def test_the_correction_explains_a_marker_it_could_not_read() -> None:
    text = citations.corrective(
        [_failed("the exact words", 1, citations.Verdict.UNPARSEABLE_MARKER)]
    )

    assert '- "the exact words" [1]: this citation cannot be read' in text


def test_the_correction_restates_a_failed_page_range() -> None:
    failed = citations.Citation(
        "the exact words", 1, 41, (0, 0), verdict=Verdict.PAGE_MISMATCH, page_end=42
    )

    assert "[1, pp. 41–42]" in citations.corrective([failed])


def test_the_correction_names_each_failed_citation_and_why() -> None:
    """A retry told only that "a citation" failed repeated the same quotation until the answer
    was released uncited (gold replay, 2026-10-22). Told which one and why, it can fix that one."""
    text = citations.corrective(
        [
            _failed("peer-reviewed or preprint literature", 2, citations.Verdict.QUOTE_NOT_FOUND),
            _failed("a finding", 9, citations.Verdict.UNKNOWN_PASSAGE),
            _failed("the exact words", 1, citations.Verdict.PAGE_MISMATCH, page=14),
        ]
    )

    assert text.startswith(citations.CORRECTIVE_INSTRUCTION)
    assert text.splitlines()[-3:] == [
        '- "peer-reviewed or preprint literature" [2]: these words are not in passage 2.',
        '- "a finding" [9]: there is no passage 9.',
        '- "the exact words" [1, p. 14]: passage 1 does not come from page 14.',
    ]


def test_a_long_failed_quotation_is_cut_in_the_correction() -> None:
    quote = "word " * 200
    text = citations.corrective([_failed(quote, 3, citations.Verdict.QUOTE_NOT_FOUND)])

    line = text.splitlines()[-1]
    assert line.startswith('- "word word')
    assert "…" in line
    assert len(line) < citations.QUOTE_IN_CORRECTION + 80


def test_with_no_violation_the_correction_is_the_instruction_alone() -> None:
    assert citations.corrective([]) == citations.CORRECTIVE_INSTRUCTION


def test_a_failure_the_answer_repeats_is_told_once() -> None:
    first = citations.Citation("a finding", 9, None, (0, 14), verdict=Verdict.UNKNOWN_PASSAGE)
    again = citations.Citation("a finding", 9, None, (20, 34), verdict=Verdict.UNKNOWN_PASSAGE)
    other = citations.Citation("a finding", 8, None, (40, 54), verdict=Verdict.UNKNOWN_PASSAGE)

    told = citations.corrective([first, again, other]).removeprefix(
        citations.CORRECTIVE_INSTRUCTION
    )

    assert told.split("\n") == [
        "",
        "",
        '- "a finding" [9]: there is no passage 9.',
        '- "a finding" [8]: there is no passage 8.',
    ]


def test_a_near_miss_is_shown_the_words_the_passage_holds() -> None:
    """A name with a letter changed was repeated on the retry until the answer was released
    uncited (2026-10-22). Shown the passage's own words, the model can copy them."""
    held = "تهدف هذه الدراسة إلى إبراز البيئة الاجتماعية في منجز الببغاء الشعري وأثرها."
    shown = Passage(
        chunk_id=CHUNK_ID,
        document_id=uuid.uuid4(),
        document_title="t",
        text=held,
        disclosure="course material",
        score=1.0,
    )
    failed = _failed(
        "تهدف هذه الدراسة إلى إبراز البيئة الاجتماعية في منجز البغبغاء الشعري",
        1,
        citations.Verdict.QUOTE_NOT_FOUND,
    )

    line = citations.corrective([failed], [shown]).splitlines()[-1]

    assert "these words are not in passage 1" in line
    assert "منجز الببغاء الشعري" in line


def test_words_the_passage_does_not_hold_get_no_suggestion() -> None:
    """Offering the nearest words of an unrelated passage would invite the model to attach its
    claim to text that says something else."""
    assert citations.closest(BODY, "the global burden of influenza fell after vaccination") is None
    line = citations.corrective(
        [_failed("the global burden of influenza fell", 1, citations.Verdict.QUOTE_NOT_FOUND)],
        [passage()],
    ).splitlines()[-1]
    assert "closest" not in line
    # Told only that the words were missing, the model repeated a sentence it remembered from
    # the paper; the line now says how to make the claim honestly instead.
    assert "state it without quotation marks and without a citation, or leave it out" in line


def test_a_long_passage_costs_a_failed_quotation_a_bounded_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every place of a passage was scored, on the event loop: seconds for one quotation where
    much of the passage reads like it (2026-12-25)."""
    scored = 0

    class Counted(difflib.SequenceMatcher[str]):
        def ratio(self) -> float:
            nonlocal scored
            scored += 1
            return super().ratio()

    monkeypatch.setattr(difflib, "SequenceMatcher", Counted)
    held = " ".join(["the cell turns sugar into energy inside the cytoplasm"] * 60)

    near = citations.closest(held, "the cell turns energy into sugar inside the cytoplasm")

    assert near == "the cell turns sugar into energy inside the cytoplasm"
    assert 0 < scored <= citations.CLOSEST_STARTS * 5


@pytest.mark.parametrize("before", [0, 1, 400])
@pytest.mark.parametrize(
    ("words", "quote"),
    [
        ("the enzyme lowers the activation energy", "this enzyme lowers the activation energy"),
        ("if it is so we go on to it", "if it is so I go on to it"),
    ],
)
def test_a_near_miss_is_found_wherever_it_stands(words: str, quote: str, before: int) -> None:
    held = " ".join(["filler"] * before + [words])

    assert citations.closest(held, quote) == words


def test_a_passage_printed_with_its_vowels_is_found_by_words_without_them() -> None:
    held = " ".join(["إلى المدرسة على الطريق"] * 20 + ["الْعِلْمُ نُورٌ يَهْدِي صَاحِبَهُ"])

    assert citations.closest(held, "العلم نور يهدي صاحبه") == text_tools.comparable(
        "الْعِلْمُ نُورٌ يَهْدِي صَاحِبَهُ"
    )


def test_a_long_quotation_is_compared_by_the_part_the_model_is_shown() -> None:
    held = "The enzyme lowers the activation energy of the reaction. " * 6
    quote = held.replace("lowers", "raises") + "None of this is in the passage at all. " * 20
    failed = _failed(quote, 1, citations.Verdict.QUOTE_NOT_FOUND)
    shown = Passage(
        chunk_id=CHUNK_ID,
        document_id=uuid.uuid4(),
        document_title="t",
        text=held,
        disclosure="course material",
        score=1.0,
    )

    line = citations.corrective([failed], [shown]).splitlines()[-1]

    assert 'the closest words it holds are "The enzyme lowers the activation energy' in line


def test_emphasis_written_into_a_quotation_is_shown_without_it() -> None:
    held = "Microbiota could be restored after standard treatment for C. trachomatis in most women."

    assert (
        citations.closest(held, "could be restored after standard treatment for *C. trachomatis*")
        == "could be restored after standard treatment for C. trachomatis"
    )


def test_an_invisible_mark_in_the_source_does_not_fail_an_exact_quotation() -> None:
    """A right-to-left mark between two words renders as nothing; a model quoting what it read
    cannot reproduce it (2026-10-22 generation, an Arabic answer released uncited for it)."""
    body = "من حيث وقت الأخذ " + "\u200f" + "بالشفعة بعد العلم بها"
    answer = '"من حيث وقت الأخذ بالشفعة بعد العلم بها" [1]'

    verification = citations.verify(answer, [passage()], chunks(page=None, body=body))

    assert verification.passed


def test_a_typographic_apostrophe_or_hyphen_reads_as_the_keyboard_one() -> None:
    """The page prints a curly apostrophe and a Unicode hyphen; the model writes the keyboard
    forms (en-051, 2026-10-22: shown the passage's exact words, the retry wrote "robot's"
    again). Founder decision 2026-10-22: each pair is one character in two typefaces."""
    body = "to improve the accuracy of the robot\u2019s movements in biofilm\u2010associated wounds"
    quote = "the accuracy of the robot's movements in biofilm-associated wounds"

    verification = citations.verify(f'"{quote}" [1]', [passage()], chunks(page=None, body=body))

    assert verification.passed
    cited = verification.citations[0]
    assert text_tools.comparable(body)[cited.char_start : cited.char_end] == quote


def test_a_dash_is_not_read_as_a_hyphen() -> None:
    """Only the apostrophe and the hyphen are folded. An en dash marks a range and a hyphen
    joins a word, so a quotation that turns one into the other is not the passage's words."""
    body = "Doses of 10\u201320 mg were given."

    verification = citations.verify(
        '"Doses of 10-20 mg were given." [1]', [passage()], chunks(page=None, body=body)
    )

    assert not verification.passed


def test_a_quotation_may_change_the_case_of_its_first_letter() -> None:
    """A writer fits a quotation into a sentence of their own by its first letter's case (ar-101,
    2026-10-22: "bureaucracy is a notion" for "Bureaucracy is a notion"). Founder decision
    2026-10-22, in either direction."""
    body = "Bureaucracy is a notion with great social visibility. the smaller the momentum."
    for quote, held in (
        ("bureaucracy is a notion", "Bureaucracy is a notion"),
        ("The smaller the momentum", "the smaller the momentum"),
    ):
        verification = citations.verify(f'"{quote}" [1]', [passage()], chunks(page=None, body=body))

        assert verification.passed
        cited = verification.citations[0]
        assert text_tools.comparable(body)[cited.char_start : cited.char_end] == held


def test_only_the_first_letter_may_differ_in_case() -> None:
    body = "Bureaucracy is a notion with great social visibility."

    for quote in ("Bureaucracy Is a notion", "bureaucracy Is a notion", "BUREAUCRACY is a notion"):
        assert not citations.verify(
            f'"{quote}" [1]', [passage()], chunks(page=None, body=body)
        ).passed


# ------------------------------------------------------------------------ markers ---


def test_markers_are_the_brackets_extract_reads_grouped_by_span() -> None:
    """A marker is its bracket only, never the quotation, and its citations taken in order are
    `extract` exactly, which is the order the writers number their rows in."""
    answer = (
        'One "cell division" [2, p. 14], a run «تفصل بها» [1] - [3], and '
        '"two nuclei" [4, pp. 14–15] then «الخلية» [1، ص 9].'
    )

    found = citations.markers(answer)

    assert [answer[marker.start : marker.end] for marker in found] == [
        "[2, p. 14]",
        "[1] - [3]",
        "[4, pp. 14–15]",
        "[1، ص 9]",
    ]
    assert [[citation.index for citation in marker.citations] for marker in found] == [
        [2],
        [1, 2, 3],
        [4],
        [1],
    ]
    assert [c for marker in found for c in marker.citations] == list(citations.extract(answer))


def test_a_quotation_holding_a_bracket_keeps_its_marker_at_the_end() -> None:
    answer = 'It reads "see [the] figure" [1, p. 3].'

    (marker,) = citations.markers(answer)

    assert answer[marker.start : marker.end] == "[1, p. 3]"


def test_a_marker_inside_code_is_not_a_citation() -> None:
    answer = 'Code `"x" [1]`, then\n```\n"y" [2]\n```\nand prose "z" [3].'

    (marker,) = citations.markers(answer)

    assert answer[marker.start : marker.end] == "[3]"


def test_an_answer_with_no_quoted_marker_has_none() -> None:
    answer = 'A bare number [1], a reference label\n[1] "Cell division."\nand "scare quotes".'

    assert citations.markers(answer) == ()
