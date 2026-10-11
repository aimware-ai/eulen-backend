"""§7.6's accepted-type registry, and the two properties it enforces by construction.

The registry is the one place the launch allowlist exists, so what is asserted here is that
it *is* that place: every family §7.6's table names has a row, every row carries the universal
mitigation, the caps are the decided numbers, and video has no row at all. A registry that
drifted from §7.6 would drift silently — the endpoint would keep serving it and the pipeline
would keep believing it.
"""

from __future__ import annotations

from collections.abc import Iterator
from importlib.util import find_spec

import pytest

from eulen.knowledge.ingestion import decoders
from eulen.knowledge.ingestion import registry as registry_module
from eulen.knowledge.ingestion.registry import (
    ACCEPTED_TYPES,
    AUDIO_MAX_BYTES,
    DOCUMENT_MAX_BYTES,
    HEAD_BYTES,
    AcceptedType,
    IngestionRoute,
    Mitigation,
    RegistryError,
    Signature,
    SniffKind,
    by_mime,
    for_routes,
    routes,
    signature_matches,
)
from tests.eulen.knowledge.ingestion.conftest import require_module

MEGABYTE = 1024 * 1024


def test_the_two_caps_are_the_decided_numbers() -> None:
    """§7.6: 25 MB for documents, images, spreadsheets and slides; 200 MB for audio.

    **[DECIDED — founder, 2026-08-21]**, so a change here is a change to a decision rather
    than to a constant.
    """
    assert DOCUMENT_MAX_BYTES == 25 * MEGABYTE
    assert AUDIO_MAX_BYTES == 200 * MEGABYTE


def test_only_audio_reaches_the_two_hundred_megabyte_cap() -> None:
    """§7.6 excludes video, so the 200 MB figure applies to audio alone."""
    large = {entry.route for entry in ACCEPTED_TYPES if entry.max_bytes > DOCUMENT_MAX_BYTES}

    assert large == {IngestionRoute.AUDIO}


def test_no_row_accepts_video() -> None:
    """**Excluded** — §7.6, and §7.7 therefore carries no video row either.

    Asserted against the MIME prefix rather than against a name, because the way a video row
    would arrive is somebody adding `video/mp4` beside the audio ones.
    """
    assert not [entry for entry in ACCEPTED_TYPES if entry.mime.startswith("video/")]


@pytest.mark.parametrize("entry", ACCEPTED_TYPES, ids=lambda entry: entry.mime)
def test_every_row_declares_magic_byte_revalidation(entry: AcceptedType) -> None:
    """§7.6 applies it to every accepted type without exception.

    Listed per row rather than assumed globally, because a row that did not carry it would be
    a type somebody had decided to trust — and the point of the mitigation list is that the
    decision is visible.
    """
    assert Mitigation.MAGIC_BYTE_REVALIDATION in entry.mitigations


@pytest.mark.parametrize(
    ("mime", "mitigation"),
    [
        ("application/pdf", Mitigation.PDF_STRUCTURAL_SANITISATION),
        ("application/x-ipynb+json", Mitigation.NOTEBOOK_OUTPUTS_STRIPPED),
        ("text/x-source", Mitigation.READ_AS_TEXT_NEVER_EXECUTED),
    ],
)
def test_the_three_named_mitigations_are_on_their_types(mime: str, mitigation: Mitigation) -> None:
    """§7.6's three consequences that are real build work rather than registry entries."""
    entry = by_mime(mime)

    assert entry is not None
    assert mitigation in entry.mitigations


@pytest.mark.parametrize(
    "family",
    [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "text/csv",
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/heic",
        "audio/mpeg",
        "text/plain",
        "text/markdown",
        "text/x-source",
        "application/x-ipynb+json",
        "application/x-bibtex",
        "application/x-research-info-systems",
    ],
)
def test_every_family_in_the_launch_allowlist_has_a_row(family: str) -> None:
    """§7.6's table, item by item. A family missing here is a promise nothing keeps."""
    assert by_mime(family) is not None


def test_a_mime_type_is_matched_without_its_parameters() -> None:
    """A client sends `text/csv; charset=utf-8`, which is the same type.

    Refusing it would be refusing a correct declaration on a formatting detail, and the
    parameters say nothing this registry decides on.
    """
    assert by_mime("text/csv; charset=utf-8") is by_mime("TEXT/CSV")


def test_an_unaccepted_type_resolves_to_nothing() -> None:
    assert by_mime("application/zip") is None
    assert by_mime("video/mp4") is None


def test_python_and_notebook_are_different_rows() -> None:
    """§7.6 treats them differently and the registry has to as well.

    A `.py` file is read as text; a `.ipynb` is JSON whose stored outputs are stripped first.
    One row for both would mean either running the strip over source that is not JSON, or
    putting a base64 image blob into the model's context.
    """
    source = by_mime("text/x-source")
    notebook = by_mime("application/x-ipynb+json")

    assert source is not None and notebook is not None
    assert ".py" in source.extensions
    assert ".ipynb" in notebook.extensions
    assert Mitigation.NOTEBOOK_OUTPUTS_STRIPPED not in source.mitigations


def test_head_bytes_covers_every_declared_signature() -> None:
    """Derived from the registry, so a deeper signature cannot read past the buffer.

    The failure this prevents is silent: a row whose marker sits at byte 20 against a 16-byte
    head would simply never match, and its type would be reported as unrecognised.
    """
    deepest = max(
        signature.offset + len(signature.prefix)
        for entry in ACCEPTED_TYPES
        for signature in entry.signatures
    )

    assert deepest <= HEAD_BYTES


def test_routes_covers_every_route_the_enum_names() -> None:
    """§7.7's route table has eight rows — the seven it was written with and the notebook
    route that makes output-stripping structural — and the enum has eight members."""
    assert routes() == frozenset(IngestionRoute)
    assert len(IngestionRoute) == 8


def test_an_unserved_route_removes_its_types_from_what_is_offered() -> None:
    """§7.6's first property: the composer is never offered a type the backend cannot
    process (§32.44).

    With no OCR engine, `IMAGE` is unserved — so every image row disappears from the offered
    set rather than remaining and failing on upload.
    """
    without_images = frozenset(IngestionRoute) - {IngestionRoute.IMAGE}
    offered = {entry.mime for entry in for_routes(without_images)}

    assert "image/png" not in offered
    assert "application/pdf" in offered


def test_a_row_sniffed_by_magic_bytes_must_declare_some() -> None:
    """A self-contradictory row fails at import rather than at upload."""
    with pytest.raises(RegistryError):
        AcceptedType(
            mime="application/x-nothing",
            extensions=(".nothing",),
            route=IngestionRoute.TEXT,
            sniff=SniffKind.MAGIC,
            mitigations=(Mitigation.MAGIC_BYTE_REVALIDATION,),
        )


def test_a_row_sniffed_by_zip_member_must_name_one() -> None:
    with pytest.raises(RegistryError):
        AcceptedType(
            mime="application/x-nothing",
            extensions=(".nothing",),
            route=IngestionRoute.STRUCTURAL,
            sniff=SniffKind.ZIP_MEMBER,
            mitigations=(Mitigation.MAGIC_BYTE_REVALIDATION,),
        )


def test_a_row_without_the_universal_mitigation_is_refused() -> None:
    """The one mitigation §7.6 applies to every type is enforced at construction.

    A row that quietly omitted it would be a type nothing re-validated, which is the whole
    thing the registry exists to make impossible.
    """
    with pytest.raises(RegistryError):
        AcceptedType(
            mime="application/x-trusted",
            extensions=(".trusted",),
            route=IngestionRoute.TEXT,
            sniff=SniffKind.MAGIC,
            signatures=(Signature(b"TRUST"),),
        )


@pytest.fixture
def fresh_canaries() -> Iterator[None]:
    """Canary results are cached per process; a test that changes what can be decoded starts
    and ends with none, so it neither inherits an answer nor leaves one behind."""
    decoders.reset()
    yield
    decoders.reset()


def _offered() -> set[str]:
    return {entry.mime for entry in for_routes(frozenset(IngestionRoute))}


def test_a_row_is_withdrawn_where_a_module_it_needs_is_absent(
    monkeypatch: pytest.MonkeyPatch, fresh_canaries: None
) -> None:
    """A row shares its route's engine and may still need something the engine does not: HEIC
    needs a decoder Pillow lacks, and a type every upload of which fails after the student has
    waited is the state §7.6's first property exists to prevent."""
    monkeypatch.setattr(
        registry_module, "find_spec", lambda name: None if name == "pi_heif" else find_spec(name)
    )

    assert "image/heic" not in _offered()
    assert "image/png" in _offered()


def test_a_row_is_withdrawn_where_its_decoder_is_present_but_cannot_decode(
    monkeypatch: pytest.MonkeyPatch, fresh_canaries: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Presence is not ability: a wheel whose native library failed to load imports fine and
    raises on the first file. The canary is what notices, and it takes only the rows that
    depend on it."""

    def broken() -> None:
        raise OSError("libwebp failed to load")

    monkeypatch.setitem(decoders.CANARIES, "webp", broken)

    with caplog.at_level("WARNING"):
        offered = _offered()

    assert "image/webp" not in offered
    assert {"image/png", "image/jpeg"} <= offered
    assert [
        record.decoder_canary for record in caplog.records if hasattr(record, "decoder_canary")
    ] == ["webp"]


def test_a_canary_is_run_once_and_its_answer_kept(
    monkeypatch: pytest.MonkeyPatch, fresh_canaries: None
) -> None:
    calls: list[int] = []
    monkeypatch.setitem(decoders.CANARIES, "png", lambda: calls.append(1))

    _offered()
    _offered()

    assert calls == [1]


def test_every_canary_a_row_names_exists_and_every_canary_is_named_by_a_row() -> None:
    """A row naming a check that is not there fails at import; a check no row names is a check
    that guards nothing."""
    named = {entry.canary for entry in ACCEPTED_TYPES if entry.canary is not None}

    assert named <= set(decoders.CANARIES)
    assert set(decoders.CANARIES) <= named


def test_a_row_naming_a_missing_canary_cannot_be_built() -> None:
    with pytest.raises(RegistryError, match="decode check"):
        AcceptedType(
            mime="image/x-test",
            extensions=(".x",),
            route=IngestionRoute.IMAGE,
            sniff=SniffKind.MAGIC,
            signatures=(Signature(b"X"),),
            mitigations=(Mitigation.MAGIC_BYTE_REVALIDATION,),
            canary="nothing",
        )


def test_heic_is_offered_where_the_decoder_decodes(fresh_canaries: None) -> None:
    """The positive half, against the real decoder: not a patched lookup but a HEIC file that
    this process just decoded."""
    require_module("pi_heif")

    assert "image/heic" in _offered()


@pytest.mark.parametrize(
    ("mime", "head"),
    [
        ("image/webp", b"\x00\x00\x00\x00\x00\x00\x00\x00WEBPVP8 "),
        ("audio/wav", b"\x00\x00\x00\x00\x00\x00\x00\x00WAVEfmt "),
    ],
)
def test_a_riff_form_type_alone_is_not_enough(mime: str, head: bytes) -> None:
    """A RIFF container is only WebP, or only WAV, if its container marker *and* its form type
    say so; the form type alone matched any file with those four bytes at offset 8."""
    entry = by_mime(mime)
    assert entry is not None

    assert not signature_matches(entry, head)
    assert signature_matches(entry, b"RIFF" + head[4:])


def test_a_row_cannot_claim_a_mitigation_its_route_does_not_perform() -> None:
    """`.ipynb` declared output-stripping while sharing the text route, whose parser stripped
    nothing. The claim is now bound to the one route that implements it."""
    with pytest.raises(RegistryError, match="notebook_outputs_stripped"):
        AcceptedType(
            mime="application/x-nothing",
            extensions=(".nothing",),
            route=IngestionRoute.TEXT,
            sniff=SniffKind.TEXT,
            mitigations=(Mitigation.MAGIC_BYTE_REVALIDATION, Mitigation.NOTEBOOK_OUTPUTS_STRIPPED),
        )


def test_a_route_cannot_serve_a_row_that_omits_the_mitigation_it_performs() -> None:
    with pytest.raises(RegistryError, match="notebook_outputs_stripped"):
        AcceptedType(
            mime="application/x-nothing",
            extensions=(".nothing",),
            route=IngestionRoute.NOTEBOOK,
            sniff=SniffKind.TEXT,
            mitigations=(Mitigation.MAGIC_BYTE_REVALIDATION,),
        )


def test_the_notebook_row_is_on_the_notebook_route() -> None:
    notebook = by_mime("application/x-ipynb+json")

    assert notebook is not None and notebook.route is IngestionRoute.NOTEBOOK
