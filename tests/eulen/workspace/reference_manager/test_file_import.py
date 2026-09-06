"""§16.1's EndNote import path: `.ris`, `.bib` and `.xml`, read-only and hardened
against a hostile upload (§32.53).
"""

from __future__ import annotations

import pytest

from eulen.workspace.reference_manager import file_import

RIS_SAMPLE = """TY  - JOUR
TI  - The Structure of Scientific Revolutions
AU  - Kuhn, Thomas S.
PY  - 1962
JO  - University of Chicago Press
DO  - 10.7208/chicago/9780226458106.001.0001
UR  - https://doi.org/10.7208/chicago/9780226458106.001.0001
ER  -
"""

BIBTEX_SAMPLE = """@book{kuhn1962structure,
  title={The Structure of Scientific Revolutions},
  author={Kuhn, Thomas S.},
  year={1962},
  publisher={University of Chicago Press},
  doi={10.7208/chicago/9780226458106.001.0001}
}
"""

ENDNOTE_XML_SAMPLE = """<?xml version="1.0"?>
<xml><records>
<record>
  <rec-number>1</rec-number>
  <ref-type name="Journal Article">17</ref-type>
  <contributors><authors>
    <author><style>Kuhn, Thomas S.</style></author>
  </authors></contributors>
  <titles>
    <title><style>The Structure of Scientific Revolutions</style></title>
    <secondary-title><style>University of Chicago Press</style></secondary-title>
  </titles>
  <dates><year><style>1962</style></year></dates>
  <electronic-resource-num><style>10.7208/chicago/9780226458106.001.0001</style></electronic-resource-num>
</record>
</records></xml>
"""

XXE_XML_SAMPLE = """<?xml version="1.0"?>
<!DOCTYPE xml [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<xml><records><record><titles><title><style>&xxe;</style></title></titles></record></records></xml>
"""


def test_ris_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_ris(RIS_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.doi == "10.7208/chicago/9780226458106.001.0001"
    assert entry.authors[0].literal == "Kuhn, Thomas S."


def test_bibtex_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_bibtex(BIBTEX_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.venue == "University of Chicago Press"


def test_endnote_xml_parses_the_core_bibliographic_fields() -> None:
    entries = file_import.parse_endnote_xml(ENDNOTE_XML_SAMPLE.encode("utf-8"))
    assert len(entries) == 1
    entry = entries[0]
    assert entry.title == "The Structure of Scientific Revolutions"
    assert entry.year == 1962
    assert entry.authors[0].literal == "Kuhn, Thomas S."
    assert entry.item_type == "Journal Article"


def test_a_malicious_external_entity_is_never_resolved() -> None:
    """The XXE hardening this module exists for: a `SYSTEM` entity referencing a local
    file must never be expanded into the parsed content, whether by raising outright or
    by parsing with the entity left inert."""
    try:
        entries = file_import.parse_endnote_xml(XXE_XML_SAMPLE.encode("utf-8"))
    except file_import.UnrecognisedReferenceFileError:
        return
    for entry in entries:
        assert "root:" not in entry.title
        assert "/etc/passwd" not in entry.title


def test_dispatch_by_extension_routes_to_the_right_parser() -> None:
    entries = file_import.parse("library.ris", RIS_SAMPLE.encode("utf-8"))
    assert entries[0].title == "The Structure of Scientific Revolutions"


def test_an_unrecognised_extension_is_refused() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse("library.pdf", b"%PDF-1.4")


def test_malformed_ris_is_refused_rather_than_silently_producing_nothing() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse_ris(b"not a ris file at all \x00\x01")


def test_malformed_endnote_xml_is_refused() -> None:
    with pytest.raises(file_import.UnrecognisedReferenceFileError):
        file_import.parse_endnote_xml(b"<not><valid")
