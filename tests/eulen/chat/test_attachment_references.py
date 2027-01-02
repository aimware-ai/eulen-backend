"""`chat.attachment_references`, the port the attachment route reaches the reference export by
(§16.4, §4.3 B5).

The implementation is registered by `eulen/main.py`'s lifespan, the one role that serves the
route, so the unregistered state is one no API process should reach. Reaching it anyway is a
refusal naming where the registration belongs, not an empty reference list: a paper whose
references exist answered as though it had none is a wrong answer.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from eulen.chat.attachment_references import (
    AttachmentReferences,
    ReferenceFormat,
    ReferenceList,
    attachment_references,
    register_attachment_references,
)
from eulen.workspace.reference_export import StoredReferences


@pytest.fixture(autouse=True)
def unregistered() -> Iterator[None]:
    """Start and end with no registration, whatever a test leaves behind."""
    register_attachment_references(None)
    yield
    register_attachment_references(None)


def test_reading_without_a_registration_names_where_the_registration_belongs() -> None:
    with pytest.raises(RuntimeError) as raised:
        attachment_references()

    assert "main.py's lifespan" in str(raised.value)


def test_a_registration_is_returned_until_it_is_withdrawn() -> None:
    references: AttachmentReferences = StoredReferences()
    register_attachment_references(references)

    assert attachment_references() is references

    register_attachment_references(None)
    with pytest.raises(RuntimeError):
        attachment_references()


def test_the_workspace_export_answers_in_the_format_asked_for() -> None:
    """`StoredReferences` renders through `reference_export.render` itself, so the attachment
    route returns exactly what the Library route does for the same entries."""
    entry = {"title": "Attention is all you need", "authors": ["A. Vaswani"], "year": "2017"}

    rendered = StoredReferences().render(uuid.uuid4(), [entry], ReferenceFormat.JSON)

    assert isinstance(rendered, ReferenceList)
    assert rendered.references[0].title == "Attention is all you need"
