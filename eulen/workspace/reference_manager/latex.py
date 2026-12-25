"""What a BibTeX field says, without the LaTeX it is written in (§16.1).

A `.bib` is LaTeX source: Müller is `M{\\"u}ller` in it, R&D is `R\\&D`, and `{DNA}` is DNA whose
capitals a style must keep. An imported record is shown, searched and printed in a reference list,
none of which is LaTeX, so it is read as the text it stands for. `bibliography.to_bibtex` writes
the other way.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from bibtexparser.latexenc import unicode_to_latex

_ACCENTS: Final = dict(
    zip(
        "`'^\"~=.Hcdbkruv",
        "\u0300\u0301\u0302\u0308\u0303\u0304\u0307\u030b\u0327\u0323\u0331\u0328\u030a\u0306\u030c",
        strict=True,
    )
)
"""LaTeX's accents, by what follows the backslash, as the marks that combine with a letter."""

_WORDS: Final[dict[str, str]] = (
    {
        word[1]: character
        # The table gives some commands several characters, the usual one first.
        for character, written in reversed(unicode_to_latex)
        if (word := re.fullmatch(r"\{?\\([A-Za-z]+) ?\}?", written))
    }
    | {
        "dots": "…",
        "textasciicircum": "^",
        "textbar": "|",
        "textbraceleft": "{",
        "textbraceright": "}",
        "textgreater": ">",
        "textless": "<",
        "textquoteleft": "\N{LEFT SINGLE QUOTATION MARK}",
        "textquoteright": "\N{RIGHT SINGLE QUOTATION MARK}",
    }
    | dict.fromkeys(("bf", "em", "it", "rm", "sc", "sl", "tt"), "")
)
"""The commands that stand for a character, by `bibtexparser`'s table and the few it lacks, and
the ones that only change the typeface."""

_SIGNS: Final = {
    "~": " ",
    "--": "\N{EN DASH}",
    "---": "\N{EM DASH}",
    "``": "\N{LEFT DOUBLE QUOTATION MARK}",
    "''": "\N{RIGHT DOUBLE QUOTATION MARK}",
    "{": "",
    "}": "",
}

_LATEX: Final = re.compile(
    r"(?P<accents>(?:\\(?:[`'^\"~=.]|[Hbcdkruv](?![A-Za-z]))\s*\{?){1,2})"
    r"(?:\\(?=[ij]\b))?(?P<letter>[A-Za-z])"
    r"|\\(?P<word>[A-Za-z]+)(?:\{\}|\s*)"
    r"|\\(?P<escaped>[&%$#_{} ]|[~^](?=\{\}))"
    r"|\$(?P<math>[A-Za-z\\^_{][^$\s]*)\$"
    r"|(?P<sign>---?|``|''|(?<=\S)~|[{}])"
)
"""One piece of LaTeX. Math is a formula in one word (`$\\alpha$`), because abstracts are exported
with their prices unescaped (`$5 to $10`), and a `~` after a space is their "about"."""


def latex_text(value: str) -> str:
    """`value` as text. A command that is not known gives its argument, or else its name."""
    return _LATEX.sub(_read, value)


def _read(found: re.Match[str]) -> str:
    if letter := found["letter"]:
        # `\\~{\\^e}`: the accent nearest the letter is the first one on it.
        marks = reversed(re.findall(r"\\(.)", found["accents"]))
        return unicodedata.normalize("NFC", letter + "".join(_ACCENTS[mark] for mark in marks))
    if word := found["word"]:
        has_argument = found.string.startswith("{", found.end())
        return _WORDS.get(word, "" if has_argument else found[0][1:].removesuffix("{}"))
    if math := found["math"]:
        return latex_text(math)
    return found["escaped"] or _SIGNS[found["sign"]]


__all__ = ["latex_text"]
