"""Escaping the code points that could make a log line render as something it is not (§25.1).

The formatter writes JSON with `ensure_ascii=False`, which is what keeps Arabic — and
every other visible non-ASCII character — readable in the emitted line. The same flag
lets the **invisible** ones through raw, and that is the hazard: Unicode *format*
characters steer rendering without appearing in it. U+202E (RIGHT-TO-LEFT OVERRIDE),
U+200F (RIGHT-TO-LEFT MARK) and the bidi isolates flip the reading direction of whatever
follows them, so a line crafted to contain them displays as text other than what it says
— the Trojan Source class (CVE-2021-42574), applied to a log line instead of to source
code. U+2028 and U+2029 are newlines to a consumer that splits records on them; U+0085
and the C1 controls, U+009B included, are control bytes to a reader that decodes a line
as Latin-1. None of this changes the bytes; all of it can change what an operator
investigating an incident believes the bytes say.

**Escaped, not stripped.** The characters are diagnostic evidence: the reader needs to
see that one was there and which one it was. Each code point is rewritten as its JSON
`\\uXXXX` escape, leaving the line one line of valid JSON whose parse returns the original
string with the original characters. Nothing is lost to diagnosis, and the reordering
trick is impossible because a `\\uXXXX` spelling has no rendering effect. Only control
and separator code points are rewritten; Arabic and the rest of Unicode pass through raw.

**A written-out table, checked against the interpreter.** Computing the set from
`unicodedata` costs about 0.3 s over the whole code space, at every process start, so the
ranges below are spelled out: the `Cc`, `Cf`, `Zl` and `Zp` ranges of Unicode 15.1, the
data set tied to the Python version this project pins. What keeps the table honest is a
test, not the table — `tests/eulen/observability/test_escaping.py` recomputes those
categories from `unicodedata` and fails in either direction if the table and the
interpreter's Unicode data drift apart, so a code point a future Python adds to one of
the four classes fails until it is added here too.
"""

from __future__ import annotations

from typing import Final

_UNSAFE_RANGES: Final[tuple[tuple[int, int], ...]] = (
    # C0 controls. `json`'s own encoder already escapes these before the table sees the
    # line; they are listed so the table is exactly the four categories, with no
    # exception for the test to know about.
    (0x0000, 0x001F),
    # DEL and the C1 controls, including U+009B, the 8-bit CSI.
    (0x007F, 0x009F),
    # Soft hyphen, the Arabic number signs and letter mark, Syriac abbreviation mark,
    # Arabic end of ayah, extended Arabic marks, Mongolian vowel separator.
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x180E, 0x180E),
    # Zero-width space, non-joiner, joiner, LRM, RLM.
    (0x200B, 0x200F),
    # Line/paragraph separators and the bidi embeddings and overrides, LRE through RLO.
    (0x2028, 0x202E),
    # Word joiner and the invisible operators; bidi isolates and the deprecated formats.
    (0x2060, 0x2064),
    (0x2066, 0x206F),
    # BOM / zero-width no-break space; interlinear annotation controls.
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    # KAITHI and Egyptian hieroglyph format controls; shorthand format controls;
    # musical symbol controls; language tag and the tag characters.
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0001, 0xE0001),
    (0xE0020, 0xE007F),
)
"""Every code point whose Unicode category is `Cc`, `Cf`, `Zl` or `Zp` (Unicode 15.1).

`Cc` cannot reorder text but is a terminal control to some readers; `Cf` is the
invisible class the bidi overrides live in; `Zl` and `Zp` split records in consumers
that treat them as newlines. The classes are the rule rather than a hand-picked list of
"dangerous" characters so the boundary has no judgement call in it — and so the test can
compare it against `unicodedata` without an exception.
"""


def _escape(code_point: int) -> str:
    """The JSON spelling of one code point: `\\uXXXX`, or a surrogate pair above the BMP.

    Supplementary code points use the pair spelling because that is what a `\\u` escape
    can carry; `json.loads` recombines the pair, so the round trip is still exact.
    """
    if code_point <= 0xFFFF:
        return f"\\u{code_point:04x}"
    supplementary = code_point - 0x10000
    return f"\\u{0xD800 + (supplementary >> 10):04x}\\u{0xDC00 + (supplementary & 0x3FF):04x}"


UNSAFE_ESCAPES: Final[dict[int, str]] = {
    code_point: _escape(code_point)
    for first, last in _UNSAFE_RANGES
    for code_point in range(first, last + 1)
}
"""`_UNSAFE_RANGES` flattened for `str.translate`, as `ordinal -> JSON escape`."""


def escape_unsafe_characters(rendered: str) -> str:
    """Rewrite every control, format and separator code point as its JSON escape.

    Applied to the serialized line rather than to any one field, so the boundary does
    not depend on a call site doing it — the same rule redaction follows (§25.1). The
    rewrite is lossless: parsing the escaped line returns the original characters.
    """
    return rendered.translate(UNSAFE_ESCAPES)
