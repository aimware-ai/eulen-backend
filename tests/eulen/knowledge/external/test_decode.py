"""Bytes to text, the way a browser reads a page (§22.1, §32.82).

The defect was silent: a page that declared its encoding only in `<meta>` was read as UTF-8,
every byte that is not valid UTF-8 became U+FFFD, and the model was handed a row of
replacement characters from a page that passed every gate. The matrix below is the one that
found it — the same Arabic article in each encoding, declared in each place a page declares one.
"""

from __future__ import annotations

import bz2
import time

import pytest

from eulen.knowledge.external.decode import decode_body, header_charset

ARABIC = (
    "مرحبا بكم في موقعنا التعليمي. يشرح هذا الدرس مفهوم الرابطة الأيونية والتساهمية "
    "في الكيمياء ويبين الفرق بين المركبات الأيونية والمركبات التساهمية من حيث الخواص "
    "الفيزيائية، وذلك لمساعدة الطلاب على فهم المقرر الدراسي بصورة أفضل."
)


def page(meta: str = "") -> str:
    return f"<html><head>{meta}<title>t</title></head><body><p>{ARABIC}</p></body></html>"


@pytest.mark.parametrize(
    ("encoding", "content_type", "meta"),
    [
        ("utf-8", "text/html; charset=utf-8", ""),
        ("utf-8", "text/html", '<meta charset="utf-8">'),
        ("utf-8", "text/html", ""),
        ("windows-1256", "text/html; charset=windows-1256", ""),
        ("windows-1256", "text/html", '<meta charset="windows-1256">'),
        (
            "windows-1256",
            "text/html",
            '<meta http-equiv="Content-Type" content="text/html; charset=windows-1256">',
        ),
        ("iso-8859-6", "text/html", '<meta charset="iso-8859-6">'),
        ("windows-1256", "text/html", ""),
    ],
    ids=[
        "utf8-header",
        "utf8-meta",
        "utf8-undeclared",
        "cp1256-header",
        "cp1256-meta",
        "cp1256-http-equiv",
        "iso8859-6-meta",
        "cp1256-undeclared",
    ],
)
def test_an_arabic_page_reads_the_same_whichever_encoding_and_wherever_declared(
    encoding: str, content_type: str, meta: str
) -> None:
    """**The measured defect.** Before this module the four cases that name their charset only
    in markup, or not at all, came back as replacement characters; all eight read correctly."""
    raw = page(meta).encode(encoding)

    decoded = decode_body(raw, content_type=content_type)

    assert ARABIC in decoded
    assert "�" not in decoded


def test_a_header_that_lies_does_not_win_over_the_bytes() -> None:
    """A server that says UTF-8 and sends windows-1256 is common; the declared encoding is a
    claim, and a claim the bytes refute falls through to the next source."""
    raw = page('<meta charset="windows-1256">').encode("windows-1256")

    assert ARABIC in decode_body(raw, content_type="text/html; charset=utf-8")


def test_a_byte_order_mark_decides_before_anything_declared() -> None:
    raw = b"\xef\xbb\xbf" + page('<meta charset="windows-1256">').encode("utf-8")

    decoded = decode_body(raw, content_type="text/html; charset=iso-8859-1")

    assert ARABIC in decoded
    assert not decoded.startswith("﻿")


def test_utf16_with_a_mark_is_read_as_utf16() -> None:
    raw = b"\xff\xfe" + page().encode("utf-16-le")

    assert ARABIC in decode_body(raw)


def test_a_markup_declaration_of_utf16_is_ignored() -> None:
    """The standard's rule: a page whose markup is readable as ASCII cannot be in UTF-16, so
    a `<meta>` that says so is wrong, and the page is read as UTF-8."""
    raw = page('<meta charset="utf-16">').encode("utf-8")

    assert ARABIC in decode_body(raw)


def test_the_latin_one_family_is_read_as_windows_1252() -> None:
    """Pages that declare ISO-8859-1 are written in windows-1252: the curly quotes and the
    dash live in the range ISO-8859-1 gives to control codes."""
    raw = (
        b'<html><head><meta charset="iso-8859-1"></head>'
        b"<body>He said \x93yes\x94 \x96 and left.</body></html>"
    )

    assert "“yes” – and left." in decode_body(raw)


def test_a_body_cut_inside_a_character_is_not_a_bad_encoding() -> None:
    """The byte cap can fall in the middle of a multi-byte character. That is a truncation, not
    evidence the declared UTF-8 is wrong, and must not send a good page into detection."""
    raw = page('<meta charset="utf-8">').encode("utf-8")
    cut = raw[: raw.index("الأيونية".encode()) + 3]  # three bytes into a two-byte-per-letter word

    decoded = decode_body(cut, content_type="text/html; charset=utf-8")

    assert "مرحبا بكم في موقعنا التعليمي" in decoded
    assert "�" not in decoded


def test_an_unknown_label_is_ignored_and_nothing_ever_raises() -> None:
    assert decode_body(b"<meta charset=x-made-up>plain ascii text") == (
        "<meta charset=x-made-up>plain ascii text"
    )
    assert isinstance(decode_body(bytes(range(256))), str)
    assert decode_body(b"") == ""


def test_a_header_of_blanks_is_read_at_once() -> None:
    started = time.thread_time()

    assert header_charset("text/html; charset=" + "\t" * 30_000) is None
    assert time.thread_time() - started < 1


@pytest.mark.parametrize("label", ["bz2", "zlib", "hex", "base64", "uu", "quopri", "undefined"])
def test_a_label_the_standard_does_not_name_is_ignored(label: str) -> None:
    """Python's registry also holds transforms, which no browser takes for an encoding. A page
    that names one is read as if it had named nothing."""
    text = page(f'<meta charset="{label}">')

    assert decode_body(text.encode(), content_type=f"text/html; charset={label}") == text


def test_a_body_is_never_unpacked_by_the_encoding_it_declares() -> None:
    """The ceilings on a body's size are applied to these bytes, before this module sees them."""
    raw = bz2.compress(bytes(1_000_000))

    decoded = decode_body(raw, content_type="text/html; charset=bz2")

    assert isinstance(decoded, str)
    assert len(decoded) <= len(raw)


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("ibm866", "Привет"),
        ("koi8-r", "Привет"),
        ("koi8-u", "Привіт"),
        ("windows-1251", "Привет"),
        ("iso-8859-7", "Καλημέρα"),
        ("tis-620", "สวัสดี"),
        ("macintosh", "déjà"),
        ("gb2312", "简体中文"),
        ("big5", "繁體中文"),
        ("shift_jis", "日本語"),
        ("euc-jp", "日本語"),
        ("iso-2022-jp", "日本語"),
        ("euc-kr", "한국어"),
    ],
)
def test_every_family_the_standard_names_is_still_read(label: str, text: str) -> None:
    raw = f'<meta charset="{label}"><p>{text}</p>'.encode(label)

    assert text in decode_body(raw)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("text/html; charset=windows-1256", "windows-1256"),
        ('text/html; Charset="UTF-8"', "UTF-8"),
        ("text/html", None),
        (None, None),
    ],
)
def test_the_header_charset_is_read_wherever_it_sits(
    value: str | None, expected: str | None
) -> None:
    assert header_charset(value) == expected
