"""Which paper an uploaded PDF holds, told from its opening pages (§32.167).

The layouts are those of real retracted papers and real notices, as Eulen's own parser reads them
(139 files from five publishers, 2027-01-01)."""

from __future__ import annotations

import pytest

from eulen.knowledge.uploaded_papers import MAX_STATED, is_headed, stated_dois

DOI = "10.1371/journal.pone.0240492"
TITLE = "AQP4-Dependent Water Transport Plays a Functional Role in Exercise-Induced Adaptations"
ARABIC = "أثر التعلّم المدمج في تنمية مهارات التفكير الناقد لدى طلبة الجامعة"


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


def test_every_doi_is_kept_once_and_no_more_than_so_many() -> None:
    assert stated_dois([f"{DOI} {DOI}", "no identifier", ""]) == [DOI]
    assert len(stated_dois(f"10.1000/{number}" for number in range(MAX_STATED * 2))) == MAX_STATED


@pytest.mark.parametrize(
    "blocks",
    [
        ["PLOS ONE", TITLE, "Davide Basco 1 , Bert Blaauw 2"],
        [TITLE.upper()],
        [f"RETRACTED ARTICLE: {TITLE}"],
        [f"RETRACTED \u200bARTICLE: {TITLE}"],
        [f"[Retracted] {TITLE}"],
        [f"{TITLE} 1"],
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
    assert is_headed(blocks, f"RETRACTED: {TITLE}")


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
        pytest.param([f"{TITLE} is a study of 30 mice"], id="a sentence"),
        pytest.param([f"{TITLE} Nature Medicine 12, 45-50 (2013)"], id="a reference, no author"),
        pytest.param([f"{TITLE} and Ageing: a new trial"], id="a longer title"),
        pytest.param(["AQP4-Dependent Water Transport Plays a"], id="a part of it"),
        pytest.param([], id="nothing"),
    ],
)
def test_a_text_that_names_the_paper_is_not_the_paper(blocks: list[str]) -> None:
    assert not is_headed(blocks, f"RETRACTED: {TITLE}")


def test_a_retraction_notice_is_not_a_retracted_paper_though_a_source_flags_it() -> None:
    for notice in (f"Retraction: {TITLE}", f"Retraction notice to “{TITLE}” [Cell 1 (2013) 2]"):
        assert not is_headed([notice], notice)


@pytest.mark.parametrize(
    "title", ["", "Retraction", "RETRACTED: Editorial", "Book reviews", "Letter to the editor", "—"]
)
def test_a_title_many_works_have_heads_none(title: str) -> None:
    assert not is_headed([title], title)


def test_accents_ligatures_and_a_scripts_own_marks_do_not_count() -> None:
    assert is_headed(["E\ufb03cacité de la thérapie génique"], "Efficacite de la therapie genique")
    assert is_headed([ARABIC.replace("ّ", "")], ARABIC)
    assert is_headed([ARABIC.replace("التعلّم", "التعـــلّم")], f"RETRACTED: {ARABIC}")
    assert not is_headed([f"تعليق على {ARABIC}"], ARABIC)
