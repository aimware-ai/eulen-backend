"""What a BibTeX field says, read out of the LaTeX it is written in (§16.1)."""

from __future__ import annotations

import pytest

from eulen.workspace import bibliography
from eulen.workspace.reference_manager.latex import latex_text


@pytest.mark.parametrize(
    ("written", "text"),
    [
        ("The {DNA} Story of {Jordan}", "The DNA Story of Jordan"),
        (r"{\'E}cole \& Co.: 50\% of R\_t", "École & Co.: 50% of R_t"),
        (r"M{\"u}ller, na\"ive and \'{e}t\'e", "Müller, naïve and été"),
        (r"Garc{\'\i}a, \v{S}afa\v{r}{\'\i}k and \c{C}elik", "García, Šafařík and Çelik"),
        (
            r"{\o}rsted, {\L}ukasz, Stra{\ss}e and Y{\i}lmaz",
            "ørsted, Łukasz, Straße and Y\N{LATIN SMALL LETTER DOTLESS I}lmaz",
        ),
        (r"Nguy{\~{\^e}}n on \d{h}ad\={\i}th", "Nguyễn on ḥadīth"),
        (r"\emph{E. coli} and {\it B. subtilis}", "E. coli and B. subtilis"),
        (r"{\LaTeX}: A System", "LaTeX: A System"),
        (r"TNF-$\alpha$ and $n$-grams", "TNF-\N{GREEK SMALL LETTER ALPHA} and n-grams"),
        ("The Cold War, 1945--1991", "The Cold War, 1945\N{EN DASH}1991"),
        (
            "``Quoted'' words",
            "\N{LEFT DOUBLE QUOTATION MARK}Quoted\N{RIGHT DOUBLE QUOTATION MARK} words",
        ),
        ("Figure~1", "Figure 1"),
        ("مقدمة في {الذكاء} الاصطناعي", "مقدمة في الذكاء الاصطناعي"),
        # Exporters leave an abstract as it was typed, where none of these is LaTeX.
        ("from $5 to $10, or $5-$10, for ~50 people", "from $5 to $10, or $5-$10, for ~50 people"),
        ("a & b, 50% of x_1, #2", "a & b, 50% of x_1, #2"),
    ],
)
def test_latex_is_read_as_the_text_it_stands_for(written: str, text: str) -> None:
    assert latex_text(written) == text


@pytest.mark.parametrize(
    "text", [r"A & B: 50% of $x$ in R_t #1 ~ {a^b} \ c", "The { problem", "}", r"\alpha", "~~"]
)
def test_what_an_export_escapes_is_read_back_as_it_was(text: str) -> None:
    assert latex_text(bibliography._escape(text)) == text


@pytest.mark.parametrize("piece", ["\\'", "\\' ", "\\a ", "{", "$a", "-", "~", "\\"])
def test_a_long_run_of_latex_is_read_promptly(piece: str) -> None:
    """Every field comes from a file a student uploads, so none may take longer than its length."""
    assert isinstance(latex_text(piece * 100_000), str)
