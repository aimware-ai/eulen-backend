"""Bytes to text, the way a browser reads a page (§22.1, §32.82).

**The defect this closes was silent and Arabic.** Rung 1 decoded a body with the charset the
`Content-Type` header named, and with UTF-8 where it named none. A page that declares its
encoding only in markup — `<meta charset="windows-1256">`, which is how a great many Arabic
university and news sites written before UTF-8 won still say it — was therefore read as UTF-8,
every byte that is not valid UTF-8 became U+FFFD (`errors="replace"`), and the text that
reached the extractor was a row of replacement characters. Nothing failed: the page was long
enough, the gate passed it, and the model was handed noise. Measured against a local server
serving the same Arabic article in each encoding, four of eight cases came back unreadable
before this module (the three with the charset only in `<meta>`, and the one with no
declaration at all); all eight read correctly after it.

**The order is the one the HTML standard gives a browser**, because the point is to read what
a person's browser reads: a byte-order mark; the header's charset; a prescan of the first
bytes for a `<meta>` declaration; and, where nothing is declared or what is declared does not
decode, detection (`trafilatura`'s own, which is `charset-normalizer` underneath and is
already the extractor Eulen depends on). Three details are the standard's rather than
convenience. A declaration that names UTF-16 in `<meta>` is ignored, because a page whose
markup is readable as ASCII cannot be in it; the Latin-1 family is read as windows-1252,
because that is what the pages that declare ISO-8859-1 are actually written in (curly quotes
and dashes live in the range ISO-8859-1 leaves for control codes); and a label the standard
does not name is no declaration at all.

**A body cut at the byte cap is not a bad body.** Rung 1 stops reading at `max_bytes`, which
can fall in the middle of a multi-byte character. Decoding is incremental and not final, so a
partial trailing sequence is held back rather than treated as proof that the declared
encoding is wrong and sending a good UTF-8 page into detection.
"""

from __future__ import annotations

import codecs
import re
from typing import Final

from trafilatura.utils import detect_encoding

PRESCAN_BYTES: Final = 4_096
"""How much of the body is searched for a `<meta>` charset declaration. The standard says 1,024;
a page that puts a long `<title>` or a stylesheet link before its declaration is still
found, and the cost is a regular expression over four kilobytes."""

_HEADER_CHARSET: Final = re.compile(r"charset\s*=\s*+[\"']?\s*([\w.:\-]+)", re.IGNORECASE)
_META_CHARSET: Final = re.compile(
    rb"<meta\b[^>]*?\bcharset\s*=\s*+[\"']?\s*([\w.:\-]+)", re.IGNORECASE
)

_BYTE_ORDER_MARKS: Final[tuple[tuple[bytes, str], ...]] = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)

_BYTE_ORDER_MARK: Final = chr(0xFEFF)
"""U+FEFF, which a UTF-16 or UTF-32 decoder leaves at the head of the text."""

_WIDE: Final = frozenset({"utf-16", "utf-16-le", "utf-16-be"})

_WHATWG: Final[dict[str, str]] = {
    "iso8859-1": "cp1252",
    "ascii": "cp1252",
    "iso8859-9": "cp1254",
    "tis-620": "cp874",
    "iso8859-11": "cp874",
    "gb2312": "gb18030",
    "gbk": "gb18030",
}
"""The labels the standard reads as a superset: what a page declaring the left-hand encoding is
actually written in."""

_STANDARD: Final = _WIDE | {
    "utf-8",
    *(f"iso8859-{part}" for part in (2, 3, 4, 5, 6, 7, 8, 10, 13, 14, 15, 16)),
    *(f"cp{page}" for page in (866, 874, *range(1250, 1259))),
    *("koi8-r", "koi8-u", "mac-roman", "mac-cyrillic", "gb18030", "big5", "big5hkscs", "cp950"),
    *("shift_jis", "cp932", "euc_jp", "iso2022_jp", "euc_kr", "cp949"),
}
"""The encodings the standard names, as Python spells them. Python's registry holds more than
encodings: `bz2`, `zlib` and `hex` are transforms, and a page that declared one would be unpacked
here, past every limit on the size of a body."""


def header_charset(content_type: str | None) -> str | None:
    """The `charset` parameter of a `Content-Type` value, or `None` where it names none."""
    if not content_type:
        return None
    match = _HEADER_CHARSET.search(content_type)
    return match.group(1) if match else None


def _codec(label: str | None, *, declared_in_markup: bool = False) -> str | None:
    if not label:
        return None
    try:
        name = codecs.lookup(label.strip()).name
    except LookupError:
        return None
    if declared_in_markup and name in _WIDE:
        return "utf-8"
    name = _WHATWG.get(name, name)
    return name if name in _STANDARD else None


def _try(raw: bytes, codec: str | None) -> str | None:
    """The whole body decoded strictly under `codec`, tolerating a partial trailing sequence."""
    if codec is None:
        return None
    try:
        return codecs.getincrementaldecoder(codec)("strict").decode(raw, final=False)
    except (UnicodeDecodeError, LookupError):
        return None


def decode_body(raw: bytes, *, content_type: str | None = None) -> str:
    """The text of `raw`, read as a browser would read it. Never raises."""
    for mark, label in _BYTE_ORDER_MARKS:
        if raw.startswith(mark):
            marked = _try(raw, label)
            if marked is not None:
                return marked.removeprefix(_BYTE_ORDER_MARK)
    meta = _META_CHARSET.search(raw[:PRESCAN_BYTES])
    declared: tuple[str | None, ...] = (
        _codec(header_charset(content_type)),
        _codec(meta.group(1).decode("ascii", "ignore") if meta else None, declared_in_markup=True),
        "utf-8",
    )
    tried: set[str] = set()
    for codec in declared:
        if codec is None or codec in tried:
            continue
        tried.add(codec)
        decoded = _try(raw, codec)
        if decoded is not None:
            return decoded
    for guess in detect_encoding(raw):
        detected = _codec(guess)
        if detected is None or detected in tried:
            continue
        tried.add(detected)
        decoded = _try(raw, detected)
        if decoded is not None:
            return decoded
    return raw.decode("utf-8", errors="replace")


__all__ = ["PRESCAN_BYTES", "decode_body", "header_charset"]
