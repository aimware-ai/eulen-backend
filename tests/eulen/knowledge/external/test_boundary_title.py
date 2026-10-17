"""The title `_title` reads must be the title the whole metadata extractor read (§6.2, §10.12).

`boundary._title` no longer calls `trafilatura.extract_metadata`: measured 2026-10-16, that
answered in 205 ms on a 147 KB page — most of it `htmldate` looking for a publication date
nothing reads — against 3.7 ms for the two functions it calls in the same order. The risk a
change like that carries is a *divergence*: a page whose title the pair cannot see where the
extractor can. These tests are that risk, asserted as the property rather than as a list of
pages: for every shape below, the cheap pair and the full extractor must agree.
"""

from __future__ import annotations

import pytest
import trafilatura

from eulen.knowledge.external import boundary, sanitize
from eulen.knowledge.external.boundary import _title

PARAGRAPH = (
    "The course policy states that attendance is recorded at every session and that the final "
    "examination counts for forty per cent of the overall grade for the module. "
)

SHAPES = {
    "head-title": "<html><head><title>Head Title</title></head><body><p>{body}</p></body></html>",
    "body-h1": "<html><head></head><body><h1>A Body Heading</h1><p>{body}</p></body></html>",
    "head-title-and-h1": (
        "<html><head><title>Head Title</title></head><body><h1>A Body Heading</h1>"
        "<p>{body}</p></body></html>"
    ),
    "og-title": (
        "<html><head><meta property='og:title' content='Open Graph Title'/></head>"
        "<body><p>{body}</p></body></html>"
    ),
    "twitter-title": (
        "<html><head><meta name='twitter:title' content='Twitter Title'/></head>"
        "<body><p>{body}</p></body></html>"
    ),
    "dc-title": (
        "<html><head><meta name='DC.title' content='Dublin Core Title'/><title>Plain</title>"
        "</head><body><p>{body}</p></body></html>"
    ),
    "two-h1": (
        "<html><head><title>Head Title</title></head><body><h1>First</h1><h1>Second</h1>"
        "<p>{body}</p></body></html>"
    ),
    "h2-only": "<html><head></head><body><h2>Only H2 Heading</h2><p>{body}</p></body></html>",
    "dotted-title": (
        "<html><head><title>example.edu</title></head><body><h1>The Real Article</h1>"
        "<p>{body}</p></body></html>"
    ),
    "no-title-anywhere": "<html><head></head><body><p>{body}</p></body></html>",
}


def page_for(shape: str) -> str:
    """One shape's markup, with the article's body in it.

    The JSON-LD shape is spliced rather than formatted: its braces are JSON, and `str.format`
    would read them as fields of its own.
    """
    if shape == "json-ld-only":
        return (
            "<html><head><script type='application/ld+json'>"
            '{"@type": "Article", "headline": "JSON-LD Headline"}'
            "</script></head><body><p>" + PARAGRAPH * 12 + "</p></body></html>"
        )
    return SHAPES[shape].replace("{body}", PARAGRAPH * 12)


def metadata_title(markup: str) -> str | None:
    """What the previous implementation answered: the whole metadata extractor's title."""
    protected, key = sanitize.protect_orthography(markup)
    metadata = trafilatura.extract_metadata(protected)
    candidate = getattr(metadata, "title", None)
    if not isinstance(candidate, str):
        return None
    restored = sanitize.strip_invisible_characters(
        sanitize.restore_orthography(candidate, key)
    ).strip()
    return restored or None


@pytest.mark.parametrize("shape", sorted(SHAPES), ids=sorted(SHAPES))
def test_the_cheap_title_pair_agrees_with_the_whole_metadata_extractor(shape: str) -> None:
    markup = page_for(shape)
    expected = metadata_title(markup)

    # `_title` reads the sanitiser's output, which is what `_run` hands it.
    sanitised = sanitize.sanitize(markup)

    assert _title(sanitised, "https://example.edu/fallback") == (
        expected if expected is not None else "https://example.edu/fallback"
    )


def test_a_page_with_no_title_anywhere_falls_back_to_the_url() -> None:
    """§10.12: `corpus_documents.title` is non-null so a passage a student cannot attribute
    never exists, and "Untitled" attributes nothing."""
    markup = "<html><head></head><body><p>" + PARAGRAPH * 12 + "</p></body></html>"

    assert _title(sanitize.sanitize(markup), "https://example.edu/x") == "https://example.edu/x"


def test_a_title_that_is_not_parseable_html_falls_back_rather_than_raising() -> None:
    """The title is read from the page's own markup; whatever that markup is, a caller gets a
    string it can cite rather than an exception."""
    assert _title("<<<not markup at all", "https://example.edu/x") == "https://example.edu/x"


def test_the_title_is_bounded_and_its_orthography_survives() -> None:
    """A title is model-visible text rendered above every passage, so it is bounded the same
    way the body's own text is — and the orthographic marks cross the extractor as tokens
    exactly as they do there (§22.1)."""
    arabic = "\u0645\u0642\u062f\u0645\u0629\u200c\u0627\u0644\u062a\u0642\u0631\u064a\u0631"
    long_title = "A title that is deliberately far longer than the bound " * 12
    markup = (
        f"<html><head><title>{long_title}</title></head><body><p>{PARAGRAPH * 12}</p></body></html>"
    )

    title = _title(sanitize.sanitize(markup), "https://example.edu/x")

    assert len(title) <= boundary.MAXIMUM_TITLE_CHARACTERS
    assert title.endswith("\u2026")

    arabic_markup = (
        f"<html><head><title>{arabic}</title></head><body><p>{PARAGRAPH * 12}</p></body></html>"
    )
    assert _title(sanitize.sanitize(arabic_markup), "https://example.edu/x") == arabic
