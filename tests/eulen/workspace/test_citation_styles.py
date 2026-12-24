"""References in the six citation styles, in English and Arabic (§16.4)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date

import pytest

from eulen.accounts.models import Language
from eulen.services import skills
from eulen.workspace.citation_styles import (
    CitationStyle,
    Name,
    Reference,
    Span,
    reference_of,
    write,
)
from eulen.workspace.models import LibraryItem, LibraryItemKind, ReferenceImportRecord
from eulen.workspace.reference_manager.entries import ItemType

SMITH, LEE = Name("Smith", "Jane A."), Name("Lee", "Bo")

ARTICLE = Reference(
    key="article",
    title="Sleep and memory",
    kind=ItemType.ARTICLE,
    authors=(SMITH, LEE),
    published_on="2020",
    venue="PLoS ONE",
    volume="12",
    issue="3",
    pages="29-40",
    doi="10.1000/xyz",
)
ARABIC_BOOK = Reference(
    key="book",
    title="علم النفس التربوي",
    kind=ItemType.BOOK,
    authors=(Name("الخطيب", "محمد"), Name("أحمد", "سعيد")),
    published_on="2015",
    publisher="دار الفكر",
    place="عمان",
    edition="3",
)


def said(spans: tuple[Span, ...]) -> str:
    """What a reference's line, or its citation, reads as."""
    return "".join(span.text for span in spans)


def test_the_styles_are_the_ones_the_skills_offer() -> None:
    offered = {
        skill.id
        for skill in skills.LIBRARY
        if skill.category is skills.SkillCategory.CITATION_STYLE
    }
    assert {style.value for style in CitationStyle} == offered


@pytest.mark.parametrize(
    ("style", "entry", "in_text"),
    [
        (
            CitationStyle.APA,
            "Smith, J. A., & Lee, B. (2020). Sleep and memory. PLoS ONE, 12(3), 29–40. "
            "https://doi.org/10.1000/xyz",
            "(Smith & Lee, 2020)",
        ),
        (
            CitationStyle.MLA,
            "Smith, Jane A., and Bo Lee. “Sleep and Memory.” PLoS ONE, vol. 12, no. 3, 2020, "
            "pp. 29–40, https://doi.org/10.1000/xyz.",
            "(Smith and Lee)",
        ),
        (
            CitationStyle.CHICAGO,
            "Smith, Jane A., and Bo Lee. “Sleep and Memory.” PLoS ONE 12, no. 3 (2020): 29–40. "
            "https://doi.org/10.1000/xyz.",
            "Jane A. Smith and Bo Lee, “Sleep and Memory,” PLoS ONE 12, no. 3 (2020): 29–40, "
            "https://doi.org/10.1000/xyz.",
        ),
        (
            CitationStyle.TURABIAN,
            "Smith, Jane A., and Bo Lee. “Sleep and Memory.” PLoS ONE 12, no. 3 (2020): 29–40. "
            "https://doi.org/10.1000/xyz.",
            "Jane A. Smith and Bo Lee, “Sleep and Memory,” PLoS ONE 12, no. 3 (2020): 29–40, "
            "https://doi.org/10.1000/xyz.",
        ),
        (
            CitationStyle.IEEE,
            "J. A. Smith and B. Lee, “Sleep and memory,” PLoS ONE, vol. 12, no. 3, pp. 29–40, "
            "2020, doi: 10.1000/xyz.",
            "[1]",
        ),
        (
            CitationStyle.HARVARD,
            "Smith, J.A. and Lee, B. (2020) “Sleep and memory,” PLoS ONE, 12(3), pp. 29–40. "
            "Available at: https://doi.org/10.1000/xyz.",
            "(Smith and Lee, 2020)",
        ),
    ],
)
def test_an_article_in_each_style(style: CitationStyle, entry: str, in_text: str) -> None:
    (written,) = write([ARTICLE], style, language=Language.EN)
    assert (said(written.entry), said(written.in_text)) == (entry, in_text)


@pytest.mark.parametrize(
    ("style", "entry", "in_text"),
    [
        (
            CitationStyle.APA,
            "الخطيب، محمد، وأحمد، سعيد. (2015). علم النفس التربوي (ط 3). دار الفكر.",
            "(الخطيب وأحمد، 2015)",
        ),
        (
            CitationStyle.MLA,
            "الخطيب، محمد، وسعيد أحمد. علم النفس التربوي. ط 3، دار الفكر، 2015.",
            "(الخطيب وأحمد)",
        ),
        (
            CitationStyle.CHICAGO,
            "الخطيب، محمد، وسعيد أحمد. علم النفس التربوي. ط 3. دار الفكر، 2015.",
            "محمد الخطيب وسعيد أحمد، علم النفس التربوي، ط 3 (دار الفكر، 2015).",
        ),
        (
            CitationStyle.TURABIAN,
            "الخطيب، محمد، وسعيد أحمد. علم النفس التربوي. ط 3. عمان: دار الفكر، 2015.",
            "محمد الخطيب وسعيد أحمد، علم النفس التربوي، ط 3 (عمان: دار الفكر، 2015).",
        ),
        (
            CitationStyle.IEEE,
            "محمد الخطيب وسعيد أحمد، علم النفس التربوي، ط 3. عمان: دار الفكر، 2015.",
            "[1]",
        ),
        (
            CitationStyle.HARVARD,
            "الخطيب، محمد وأحمد، سعيد (2015) علم النفس التربوي. ط 3. عمان: دار الفكر.",
            "(الخطيب وأحمد، 2015)",
        ),
    ],
)
@pytest.mark.parametrize("language", list(Language))
def test_an_arabic_book_keeps_arabic_terms_whatever_the_document_is_in(
    language: Language, style: CitationStyle, entry: str, in_text: str
) -> None:
    (written,) = write([ARABIC_BOOK], style, language=language)
    assert (said(written.entry), said(written.in_text)) == (entry, in_text)


def _in_every_field(text: str) -> Reference:
    return Reference(
        key="x",
        title=text,
        kind=ItemType.CHAPTER,
        authors=(Name(text, text),),
        editors=(Name(text),),
        published_on="2020",
        venue=text,
        volume=text,
        issue=text,
        pages=text,
        publisher=text,
        place=text,
        edition=text,
        doi=text,
    )


def test_a_title_that_looks_like_code_is_printed_and_never_run() -> None:
    hostile = 'Cost $#read("/etc/passwd")$ {a} \\ #b *c* _d_ <e> @f'
    for style in (CitationStyle.APA, CitationStyle.IEEE, CitationStyle.HARVARD):
        (written,) = write([_in_every_field(hostile)], style, language=Language.EN)
        assert hostile in said(written.entry)


@pytest.mark.parametrize("character", ["\x01", "\x7f", "\ufffe", "\n"])
def test_a_character_no_page_can_hold_does_not_stop_the_list(character: str) -> None:
    (written,) = write([_in_every_field(f"a{character}b")], CitationStyle.APA, language=Language.EN)
    assert said(written.entry).startswith("a b, ")


@pytest.mark.parametrize(
    "url",
    ["n/a", "http://ex.org:99999/", "<Go to ISI>://WOS:000271", "http://a b", "mailto:a@b.org"],
)
def test_an_address_that_is_not_one_is_left_out_and_does_not_stop_the_list(url: str) -> None:
    page = Reference(key="page", title="A page", kind=ItemType.WEBPAGE, url=url)
    written = write([page, ARTICLE], CitationStyle.APA, language=Language.EN)
    assert [each.key for each in written] == ["page", "article"]
    assert said(written[0].entry) == "A page. (n.d.)."


@pytest.mark.parametrize(
    ("url", "printed"),
    [
        ("https://example.org/x", "https://example.org/x"),
        ("https://example.org", "https://example.org/"),
        ("https://example.org/a b", "https://example.org/a%20b"),
        ("www.example.org/x", "https://www.example.org/x"),
    ],
)
def test_nothing_is_written_on_to_an_address(url: str, printed: str) -> None:
    """IEEE ends an entry with the address, and a full stop after it would become part of it."""
    page = Reference(key="page", title="A page", kind=ItemType.WEBPAGE, url=url)
    (written,) = write([page], CitationStyle.IEEE, language=Language.EN)
    assert said(written.entry).endswith(f" {printed}")


@pytest.mark.parametrize("style", list(CitationStyle))
def test_an_arabic_reference_joins_its_authors_and_leaves_a_publishers_name(
    style: CitationStyle,
) -> None:
    published_abroad = replace(ARABIC_BOOK, publisher="Taylor & Francis")
    (written,) = write([published_abroad], style, language=Language.AR)
    entry, kept, _ = said(written.entry).partition("Taylor & Francis")
    assert kept
    assert " و" in entry
    assert "&" not in entry


def test_an_ampersand_in_an_arabic_title_stays_in_it() -> None:
    by_a_ministry = replace(
        ARABIC_BOOK, title="البرمجة بلغة C & .NET", authors=(Name("وزارة التعليم"),)
    )
    (written,) = write([by_a_ministry], CitationStyle.APA, language=Language.AR)
    assert "C & .NET" in said(written.entry)


def test_two_works_of_one_year_are_told_apart_by_title() -> None:
    other = replace(ARTICLE, key="other", title="Attention", doi=None)
    written = write([ARTICLE, other], CitationStyle.APA, language=Language.EN)
    assert [(each.key, said(each.in_text)) for each in written] == [
        ("other", "(Smith & Lee, 2020a)"),
        ("article", "(Smith & Lee, 2020b)"),
    ]


def test_a_repeated_author_is_written_out_each_time() -> None:
    other = replace(ARTICLE, key="other", title="Attention")
    for style in (CitationStyle.MLA, CitationStyle.CHICAGO):
        for each in write([ARTICLE, other], style, language=Language.EN):
            assert said(each.entry).startswith("Smith, Jane A., and Bo Lee.")


def test_a_numbered_style_keeps_the_order_of_first_citation() -> None:
    written = write([ARABIC_BOOK, ARTICLE], CitationStyle.IEEE, language=Language.EN)
    assert [(each.key, each.number, said(each.in_text)) for each in written] == [
        ("book", 1, "[1]"),
        ("article", 2, "[2]"),
    ]


def test_the_document_s_language_lists_its_own_references_first() -> None:
    references = [ARTICLE, ARABIC_BOOK]
    english = write(references, CitationStyle.APA, language=Language.EN)
    arabic = write(references, CitationStyle.APA, language=Language.AR)
    assert [each.key for each in english] == ["article", "book"]
    assert [each.key for each in arabic] == ["book", "article"]
    assert {said(each.entry) for each in english} == {said(each.entry) for each in arabic}


def test_the_list_is_alphabetical_by_name_then_year() -> None:
    def work(key: str, year: str | None, *names: str) -> Reference:
        authors = tuple(Name(name) for name in names)
        return Reference(key=key, title=key, authors=authors, published_on=year)

    listed = write(
        [
            work("1", "2001", "Zed"),
            work("2", "2010", "Abe", "Cat"),
            work("3", "2020", "Abe"),
            work("4", "2011", "Abe"),
            work("5", None, "Abe"),
            work("The Bee", "1999"),
        ],
        CitationStyle.APA,
        language=Language.EN,
    )
    assert [each.key for each in listed] == ["5", "4", "3", "2", "The Bee", "1"]


@pytest.mark.parametrize("style", list(CitationStyle))
def test_nothing_is_invented_for_a_reference_that_is_only_a_title(style: CitationStyle) -> None:
    (written,) = write([Reference(key="t", title="Notes")], style, language=Language.EN)
    left = said(written.entry).replace("Notes", "").strip(" .()")
    assert left in ("", "n.d", "no date")


def test_an_article_without_a_volume_is_not_called_a_preprint() -> None:
    bare = replace(ARTICLE, volume=None, issue=None, pages=None, doi=None)
    (written,) = write([bare], CitationStyle.HARVARD, language=Language.EN)
    assert said(written.entry) == "Smith, J.A. and Lee, B. (2020) “Sleep and memory,” PLoS ONE."


def test_a_web_page_says_when_it_was_opened() -> None:
    page = Reference(
        key="p",
        title="صفحة",
        kind=ItemType.WEBPAGE,
        url="https://example.com/x",
        accessed_on=date(2026, 12, 1),
    )
    (written,) = write([page], CitationStyle.APA, language=Language.AR)
    assert said(written.entry) == "صفحة. (د.ت). استرجع في 1 ديسمبر 2026، من https://example.com/x"


@pytest.mark.parametrize(
    ("published", "year"),
    [
        ("2020-13-45", "2020"),
        ("2020-02-31", "2020, February"),
        ("٢٠٢٠", "n.d."),
        ("soon", "n.d."),
        ("", "n.d."),
    ],
)
def test_a_date_that_is_not_one_does_not_stop_the_list(published: str, year: str) -> None:
    page = Reference(
        key="p", title="Page", kind=ItemType.WEBPAGE, authors=(SMITH,), published_on=published
    )
    (written,) = write([page], CitationStyle.APA, language=Language.EN)
    assert f"({year})" in said(written.entry)


def test_a_stored_record_is_cited_from_its_own_fields() -> None:
    item = LibraryItem(
        id=uuid.uuid4(), kind=LibraryItemKind.REFERENCE_IMPORT, title="Library title"
    )
    record = ReferenceImportRecord(
        title="On theses",
        normalised_title="on theses",
        authors=[
            {"given": "Thomas S.", "family": "Kuhn"},
            {"literal": "Ministry of Education, Jordan"},
        ],
        year=1962,
        venue="Univ. of X",
        item_type="mastersthesis",
        raw_metadata={"ENTRYTYPE": "mastersthesis", "type": "Master's thesis"},
    )
    (written,) = write([reference_of(item, record)], CitationStyle.APA, language=Language.EN)
    assert said(written.entry) == (
        "Kuhn, T. S., & Ministry of Education, Jordan. (1962). On theses [Master's thesis]. "
        "Univ. of X."
    )


def test_an_item_with_no_record_is_its_title() -> None:
    item = LibraryItem(kind=LibraryItemKind.UPLOAD, title="Lecture 3.pdf")
    assert reference_of(item, None).title == "Lecture 3.pdf"


def test_italics_fall_on_the_journal() -> None:
    (written,) = write([ARTICLE], CitationStyle.APA, language=Language.EN)
    assert [span.text for span in written.entry if span.italic] == ["PLoS ONE", "12"]


def test_no_references_is_an_empty_list() -> None:
    assert write([], CitationStyle.APA, language=Language.EN) == ()
