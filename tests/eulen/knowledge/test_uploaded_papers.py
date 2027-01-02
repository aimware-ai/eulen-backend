"""Which paper an uploaded PDF holds, told from its opening pages (§32.167).

The layouts are those of real retracted papers and of real texts about papers, as Eulen's own parser
reads them (§32.167 says how many, and how many were told right)."""

from __future__ import annotations

from random import Random
from timeit import repeat

import pytest

from eulen.knowledge.uploaded_papers import (
    MAX_STATED,
    OPENING_PAGES,
    Opening,
    stated_dois,
    states_only,
)

DOI = "10.1371/journal.pone.0240492"
TITLE = "AQP4-Dependent Water Transport Plays a Functional Role in Exercise-Induced Adaptations"
ARABIC = "أثر التعلّم المدمج في تنمية مهارات التفكير الناقد لدى طلبة الجامعة"
PROSE = "Water leaves the muscle fibre through a channel, and training changes how much. " * 10


@pytest.mark.parametrize(
    "printed",
    [
        f"https://doi.org/{DOI}",
        f"doi: {DOI.upper()}",
        f"DOI:{DOI}.",
        f"({DOI})",
        f"See “{DOI}”, and the rest.",
        "https://doi.org/10.1371/journal. pone.0240492",
        "https://doi.org/10.1371/journal.\npone.0240492 October 19, 2020",
        "10.1371/ journal.pone.0240492",
        "10.1371/journal.pone.\u200b0240492",
        f"https://www.frontiersin.org/articles/{DOI}/full",
        f"https://onlinelibrary.wiley.com/doi/pdf/{DOI}?download=true",
        f"{DOI}(0123456789().,-volV)(0123456789().",
        f"{DOI}\u060c",
    ],
)
def test_a_doi_is_read_however_the_page_prints_it(printed: str) -> None:
    assert DOI in stated_dois([printed])


def test_a_doi_that_has_brackets_keeps_them() -> None:
    assert stated_dois(["10.1016/S0140-6736(20)31180-6."])[0] == "10.1016/s0140-6736(20)31180-6"


@pytest.mark.parametrize(
    "hostile",
    [
        pytest.param("10.1000/" + "}" * 1_000_000, id="brackets nobody opened"),
        pytest.param("10.1000/" + "(" * 1_000_000 + ")" * 1_000_000, id="brackets"),
        pytest.param("10.1000/" + "a/" * 1_000_000, id="a path without end"),
        pytest.param("10.1000/x. " * 200_000, id="one DOI over and over"),
        pytest.param("10.1000/a-" + " " * 1_000_000, id="space after a broken one"),
        pytest.param("\ufdfa10.1000/" * 200_000, id="characters that unfold"),
    ],
)
def test_no_page_takes_long_to_read(hostile: str) -> None:
    """A kilobyte of PDF unpacks to megabytes of text.

    The bound is for work that grows out of proportion to the page, not for speed: the slowest of
    these takes half a second, and up to 1.5 on a CI machine that measures coverage. Without the
    limit on a DOI's length or on the page, one of them takes 7 seconds or more.
    """
    assert min(repeat(lambda: stated_dois([hostile, hostile]), number=1, repeat=3)) < 5


def test_no_text_a_page_can_hold_stops_it_or_cannot_be_stored() -> None:
    """Half a surrogate pair cannot be written in UTF-8, and Postgres takes no null character."""
    assert stated_dois([f"{DOI}\ud835 and {DOI}\x00.9"]) == [DOI]
    drawn = Random(167)
    marks = [*"10./()[]{}<>%#?&:;,-_ \n\x00\x85\ud800\udfff\ufdfa\u202eأé", "10.1000/", "doi.org/"]
    for _ in range(3_000):
        for doi in stated_dois(["".join(drawn.choices(marks, k=40))]):
            assert "\x00" not in doi.encode().decode()


def test_every_doi_is_kept_once_and_no_more_than_so_many() -> None:
    assert stated_dois([f"{DOI} {DOI}", "no identifier", ""]) == [DOI]
    assert len(stated_dois(f"10.1000/{number}" for number in range(MAX_STATED * 2))) == MAX_STATED


def headed(blocks: list[str], title: str, *, text: str = PROSE) -> bool:
    return Opening(["\n\n".join([*blocks, text])]).is_headed_by(title)


@pytest.mark.parametrize(
    "blocks",
    [
        ["PLOS ONE", TITLE, "Davide Basco 1 , Bert Blaauw 2"],
        [TITLE.upper()],
        [f"RETRACTED ARTICLE: {TITLE}"],
        [f"RETRACTED \u200bARTICLE: {TITLE}"],
        [f"[Retracted] {TITLE}"],
        [f"{TITLE} RETRACTED:"],
        ["RETRACTED ARTICLE", "ORIGINAL RESEARCH", TITLE],
        ["Corrected: Retraction", "REVIEW", TITLE],
        [f"Citation: Basco D (2013) {TITLE}. PLoS ONE 8", "Editor: A. Name", TITLE],
        [
            "AQP4-Dependent Water Transport Plays a",
            "Functional Role in Exercise-Induced Adaptations",
        ],
        [
            "AQP4-Dependent Water Trans-\nport Plays a Func\u00adtional Role in Exercise-Induced "
            "Adaptations"
        ],
        [f"{TITLE} V. V. Basco 1 , B. Blaauw 2,3"],
        [f"{TITLE} Ya-Wen Basco 1† , Bert Blaauw 2* and Ester Aso 3"],
        [f"{TITLE} Maria de la Basco1, Bert Blaauw2"],
    ],
)
def test_a_paper_is_headed_by_its_title(blocks: list[str]) -> None:
    assert headed(blocks, f"RETRACTED: {TITLE}")


def test_a_title_on_the_page_after_a_cover_sheet_heads_the_paper() -> None:
    cover = "University Repository\n\nThis version is the publisher's."
    assert Opening([cover, f"{TITLE}\n\n{PROSE}"]).is_headed_by(TITLE)
    assert not Opening(["Comment on", f"{TITLE}\n\n{PROSE}"]).is_headed_by(TITLE)


@pytest.mark.parametrize(
    "above",
    [
        "Comment on:",
        "Comment on",
        "Commentary",
        "Invited commentary",
        "Reply to",
        "Response",
        "Authors' response to",
        "Response to the reviewers' comments",
        "Peer review report",
        "Peer Review File",
        "Transparent Peer Review Process File",
        "Open peer-review report",
        "Author response to reviewers",
        "Decision Letter - Jane Doe",
        "Retraction of:",
        "Partial retraction",
        "Correction for",
        "Rebuttal",
        "In reply",
        "ردود على",
        "تعليقات على",
        "تقارير المحكّمين",
        "Reviewer comments",
        "Decision Letter 0",
        "Erratum to",
        "Erratum: Cell 12 (2013)",
        "Corrigendum",
        "Addendum",
        "Retraction notice to",
        "Retraction",
        "Publisher Correction",
        "Author Correction: Cells",
        "Editorial Expression of Concern",
        "Statement of Retraction",
        "Notice of Retraction, 12 May 2015",
        "The publisher's withdrawal notice",
        "تعليق على",
        "ردّ على",
        "إشعار سحب بحث",
        "سحب البحث",
        "تصحيح",
        "تقرير المحكّم",
    ],
)
def test_what_is_published_about_a_paper_is_not_headed_by_it(above: str) -> None:
    for title in (TITLE, ARABIC):
        assert not headed([above, title], title)
        assert not headed([above, "A Journal, 2015", title], title)


@pytest.mark.parametrize(
    "above",
    [
        "Contents lists available at ScienceDirect",
        "LETTER",
        "Letters",
        "Critical Care Medicine",
        "Lecture Notes in Computer Science",
        "Seminars in Oncology",
        "Comments in Modern Physics",
        "Response Surfaces",
        "Editorial Board: A. Name",
        "Responsible Editor: A. Name",
        "Reviewed by: A. Name",
        "Original article:",
        "تقرير حالة",
        "مراجعة",
        "مجلة التعليق السياسي",
    ],
)
def test_what_a_journal_prints_over_a_paper_of_its_own_silences_nothing(above: str) -> None:
    for title in (TITLE, ARABIC):
        assert headed([above, title], title)


@pytest.mark.parametrize(
    "above",
    [
        "Homework 2\n\nRead this paper and answer the questions.",
        "Translated summary",
        "Journal club, 3 March",
        "الواجب الثالث",
        "ملخص البحث",
    ],
)
def test_a_students_own_text_headed_by_the_paper_is_told_of_the_paper(above: str) -> None:
    """On purpose (§32.167): what is said is that the paper was retracted, and not the file."""
    assert headed([above, TITLE], TITLE)


@pytest.mark.parametrize(
    "title",
    [
        "Removal of heavy metals from waste water by activated carbon",
        "Response of maize to drought under field conditions",
        "Response to antidepressants in adolescents with depression",
        "Withdrawal of beta blockers before major surgery",
        "Correction of scoliosis with magnetic growing rods",
        "Correction for multiple testing in studies of the whole genome",
        "Retraction of the lower eyelid after surgery of the orbit",
        "In reply to stress: how plants close their stomata",
        "Decision letter templates and the time to publication",
        "Critical role of aquaporins in skeletal muscle",
        "Index of cardiac sympathetic activity in heart failure",
        "Erratic pacing in patients with an implanted device",
        "Peer review of teaching in schools of medicine",
    ],
)
def test_a_papers_own_title_is_not_taken_for_a_notices(title: str) -> None:
    assert headed(["A Journal", title], title)


@pytest.mark.parametrize(
    "blocks",
    [
        pytest.param([f"Retraction: {TITLE}", "Retracts", TITLE], id="a notice that repeats it"),
        pytest.param([f"Retraction Note to: {TITLE}"], id="a publisher's note"),
        pytest.param(["Retraction", f"Retracted: {TITLE}", "A. Editor"], id="a notice under one"),
        pytest.param([f"Comment on “{TITLE}”"], id="a comment"),
        pytest.param([f"Correction to: {TITLE}"], id="a correction"),
        pytest.param([f"1. Basco D, Blaauw B. {TITLE}. PLoS ONE 2013."], id="a reference"),
        pytest.param([f"{TITLE}. Basco D. PLoS ONE 2013;8:e58712."], id="a title-first reference"),
        pytest.param([f"{TITLE} 12"], id="an entry with its page"),
        pytest.param([f"{TITLE} ........ 12"], id="an entry with dots"),
        pytest.param([f"{TITLE} is a study of 30 mice"], id="a sentence"),
        pytest.param([f"{TITLE} Nature Medicine 12, 45-50 (2013)"], id="a reference, no author"),
        pytest.param([f"{TITLE} and Ageing: a new trial"], id="a longer title"),
        pytest.param(["AQP4-Dependent Water Transport Plays a"], id="a part of it"),
        pytest.param([*(f"Entry {n}" for n in range(40)), TITLE], id="far down its page"),
        pytest.param([], id="nothing"),
    ],
)
def test_a_text_that_names_the_paper_is_not_the_paper(blocks: list[str]) -> None:
    assert not headed(blocks, f"RETRACTED: {TITLE}")


def test_pages_without_a_paragraph_are_a_list_and_not_a_paper() -> None:
    """A reading list under any heading at all: its entries are short."""
    entries = [TITLE, "Basco D, Blaauw B", DOI, *(f"Another paper, number {n}" for n in range(40))]
    assert not headed(["For Tuesday", *entries], TITLE, text="")


def test_a_file_that_prints_another_works_doi_is_not_one_paper() -> None:
    assert states_only(stated_dois([f"{DOI} https://www.site.org/articles/{DOI}/full"]), DOI)
    assert states_only(stated_dois(["10.1371/journal. pone.0240492"]), DOI)
    for between in (" ", "; ", ";", "\n", ". See also "):
        both = stated_dois([f"{DOI}{between}10.1371/journal.pone.0999999"])
        assert not states_only(both, DOI), between


@pytest.mark.parametrize(
    ("after", "only"),
    [
        (".r001", False),
        (".s001", False),
        ("-rc1", False),
        ("/supp-1", False),
        ("/reviews", False),
        ("/peer-review", False),
        ("/v1/review1", False),
        ("/v1/decision1", False),
        ("/v2/response1", False),
        ("/corrigendum", False),
        (".correction", False),
        (".retraction", False),
        ("/v1/full", True),
        (".g001", True),
        ("/table-2", True),
        ("/v2", True),
        ("/full", True),
        (".vol.:(0123456789)", True),
        ("/5736064", True),
    ],
)
def test_a_review_of_a_paper_or_a_file_beside_it_is_not_the_paper(after: str, only: bool) -> None:
    """Of what follows its DOI, where a publisher names a part so or a page only runs on."""
    assert states_only([DOI + after, DOI], DOI) is only


def test_a_retraction_notice_is_not_a_retracted_paper_though_a_source_flags_it() -> None:
    for notice in (f"Retraction: {TITLE}", f"Retraction notice to “{TITLE}” [Cell 1 (2013) 2]"):
        assert not headed([notice], notice)


@pytest.mark.parametrize(
    "title",
    ["", "?", "Retraction", "RETRACTED: Editorial", "Book reviews", "Letter to the editor", "—"],
)
def test_a_title_many_works_have_heads_none(title: str) -> None:
    assert not headed([title], title)


def test_accents_ligatures_and_a_scripts_own_marks_do_not_count() -> None:
    assert headed(["E\ufb03cacité de la thérapie génique"], "Efficacite de la therapie genique")
    assert headed([ARABIC.replace("ّ", "")], ARABIC)
    assert headed([ARABIC.replace("التعلّم", "التعـــلّم")], f"RETRACTED: {ARABIC}")


@pytest.mark.parametrize(
    "page",
    [
        pytest.param("a\n\n" * 300_000, id="blocks of one letter"),
        pytest.param("\ufdfa\n\n" * 300_000, id="characters that unfold"),
        pytest.param("\n \n" * 300_000, id="blocks of nothing"),
        pytest.param(f"{TITLE} " + "A-" * 500_000, id="a name without end"),
        pytest.param(f"{TITLE} " + "A " * 500_000, id="names without end"),
    ],
)
def test_no_opening_takes_long_to_compare(page: str) -> None:
    """With as many titles as one file can be asked about. The quickest of three."""

    def compare() -> None:
        opening = Opening([f"{PROSE}\n\n{page}"] * OPENING_PAGES)
        for _ in range(MAX_STATED):
            opening.is_headed_by(TITLE)

    assert min(repeat(compare, number=1, repeat=3)) < 0.5
