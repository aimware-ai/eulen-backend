"""Each way the pipeline refuses an attachment, recorded as its own reason (§7.7, §26.3).

The same three refusals `tests/eulen/workspace/test_library_ingestion.py` holds for a
Library upload, on the attachment path: a PDF the structural sanitiser cannot make safe, an
image with no route configured to read it, and a citation file with no records in it. Each is
a different fact with a different remedy, so each is a different stable code. (That a failed
ingestion returns its reservation is `test_ingestion.py`'s metering tests' subject.)
"""

from __future__ import annotations

import uuid

import pytest

from eulen.accounts.credits import CreditService
from eulen.chat.attachments import IngestStatus
from eulen.data.engine import Database
from eulen.knowledge.ingestion.upload import IngestErrorReason
from tests.eulen.chat.test_ingestion import (
    PDF,
    FakeStorage,
    _attachment,
    _ingestor,
    metering,
    student,
)
from tests.eulen.knowledge.ingestion.conftest import png

__all__ = ["metering", "student"]  # fixtures, imported so this module can request them


@pytest.mark.parametrize(
    ("data", "mime", "reason"),
    [
        (b"%PDF-1.7\n" + b"\x00garbage" * 50, PDF, IngestErrorReason.NOT_SANITISABLE),
        (png(), "image/png", IngestErrorReason.ROUTE_UNAVAILABLE),
        (b"hello there, no records", "application/x-bibtex", IngestErrorReason.PARSE_FAILED),
    ],
    ids=["not-sanitisable", "no-route-configured", "unparseable"],
)
async def test_each_way_the_pipeline_refuses_is_its_own_reason(
    database: Database,
    student: uuid.UUID,
    metering: CreditService,
    data: bytes,
    mime: str,
    reason: str,
) -> None:
    identifier, key = await _attachment(database, student, data, mime=mime, filename="upload")

    result = await _ingestor(database, FakeStorage({key: data}), metering).run(identifier)

    assert result.status is IngestStatus.FAILED
    assert result.error_reason == reason
