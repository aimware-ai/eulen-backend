"""§26.2's attachment routes, and §7.6's two properties at the boundary that enforces them.

**The upload endpoint checks what it can see and refuses to pretend about the rest.** With a
presigned upload the API never holds the bytes, so what it validates is the *declaration* —
both halves of which the capabilities endpoint already published, which is why a client that
read it cannot fail either. The bytes are checked by the ingestion job, against what actually
landed.

The ownership cases hold §32.21's tenant filter on the one route that issues a presigned read:
`data/objects.py` signs whatever key it is given and knows nothing about who is asking, so the
check has to be here, where the identity is.

Against the real application on real Postgres and real Redis, like every other route test in
this package: what is being verified is the wiring — the authorization dependency, the
registry filter, the reservation — rather than a rebuilt copy of it.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import pytest
from fastapi import FastAPI, status
from sqlalchemy import select

from config import AppSettings, Environment, load_settings
from eulen.accounts import errors
from eulen.accounts.credits import CreditService
from eulen.accounts.errors import ErrorCode
from eulen.accounts.ledger import open_exposure
from eulen.accounts.metering import Action, CreditLedgerEntry, LedgerStatus
from eulen.accounts.subscriptions import resolve as resolve_subscription
from eulen.blocks import JobQueue
from eulen.chat.attachment_context import MAXIMUM_ATTACHMENTS_PER_MESSAGE
from eulen.chat.attachment_router import INGEST_ATTACHMENT_JOB
from eulen.chat.attachments import Attachment, IngestStatus
from eulen.data.engine import Database
from eulen.data.objects import (
    ObjectStorage,
    StoragePrefix,
    content_addressed_key,
    sha256_digest,
)
from eulen.data.redis import RedisConnection
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.parsers import DocumentParseError, PageImage, ParsedDocument
from eulen.knowledge.ingestion.registry import ACCEPTED_TYPES, AUDIO_MAX_BYTES, DOCUMENT_MAX_BYTES
from eulen.knowledge.ingestion.runtime import IngestionRuntime
from eulen.knowledge.ingestion.staging import reading_for, staged_key
from eulen.knowledge.ingestion.upload import IngestErrorReason, UploadIngestor, UploadJob
from eulen.knowledge.models import CorpusDocument, CorpusDocumentReferences, DocumentKind
from tests.conftest import (
    StubIdentityProvider,
    bearer,
    unreachable_broker,
    until_waiting_on_a_lock,
)
from tests.eulen.chat.test_ingestion import (
    PAGE_CREDITS,
    FakeStorage,
    _BrokenOcr,
    _image_pipeline,
    _ingestor,
    _ledger_entry,
    _metering,
    _never_requeued,
    _picture_state,
)
from tests.eulen.knowledge.ingestion.conftest import png

PDF = "application/pdf"
MP3 = "audio/mpeg"

TOKEN = "attachment-student"
OTHER_TOKEN = "another-student"

DIGEST = sha256_digest(b"a lecture handout")


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(TOKEN)
    response = await api.get("/v1/me", headers=bearer(TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


@pytest.fixture
async def other_student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    identity.issue(OTHER_TOKEN, email="other@example.edu.jo")
    response = await api.get("/v1/me", headers=bearer(OTHER_TOKEN))
    assert response.status_code == status.HTTP_200_OK
    return uuid.UUID(response.json()["id"])


@pytest.fixture
def metering(
    api_settings: AppSettings, redis: RedisConnection, database_from: Database
) -> CreditService:
    return _metering(api_settings, redis, database_from)


@pytest.fixture
def database_from(api_app: FastAPI) -> Database:
    """The database the running application is using, so a test reads what it wrote."""
    from eulen.chat.runtime import STATE_ATTRIBUTE, ChatRuntime

    runtime = getattr(api_app.state, STATE_ATTRIBUTE)
    assert isinstance(runtime, ChatRuntime)
    return runtime.database


def _body(**overrides: object) -> dict[str, object]:
    request: dict[str, object] = {
        "filename": "lecture-07-slides.pdf",
        "mime": PDF,
        "bytes": 240_000,
        "sha256": DIGEST,
    }
    request.update(overrides)
    return request


# ------------------------------------------------------- the capabilities registry ---


async def test_the_registry_publishes_what_may_be_uploaded(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§7.6's first property: the composer never offers a type the backend cannot process."""
    response = await api.get("/v1/capabilities/attachments", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    accepted = {entry["mime"] for entry in response.json()["accepted"]}
    assert {PDF, "text/plain", "text/markdown"} <= accepted


async def test_the_registry_publishes_both_caps(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Caps are disclosed by the capabilities endpoint, never discovered on rejection
    (§7.6)."""
    body = (await api.get("/v1/capabilities/attachments", headers=bearer(TOKEN))).json()

    assert body["document_max_bytes"] == DOCUMENT_MAX_BYTES
    assert body["audio_max_bytes"] == AUDIO_MAX_BYTES


async def test_the_registry_discloses_no_internal_mechanics(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§26.3: no model name, no engine, no retrieval tier, no vendor.

    A client needs what to put in a file picker and what cap to enforce; that a scan goes to
    OCR is not something it needs to know in order to offer one.
    """
    body = (await api.get("/v1/capabilities/attachments", headers=bearer(TOKEN))).json()

    assert set(body["accepted"][0]) == {"mime", "extensions", "max_bytes"}
    assert "engine" not in body


async def test_an_unconfigured_route_is_not_offered(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§32.44: the test profile configures no transcription model, so audio is absent rather
    than offered and refused."""
    body = (await api.get("/v1/capabilities/attachments", headers=bearer(TOKEN))).json()

    assert MP3 not in {entry["mime"] for entry in body["accepted"]}


async def test_the_registry_needs_a_principal(api: httpx2.AsyncClient) -> None:
    """§5.3 is deny-by-default, so an unauthenticated caller learns nothing about this
    deployment's engines."""
    response = await api.get("/v1/capabilities/attachments")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


# ------------------------------------------------------------------------ the upload ---


async def test_an_upload_opens_a_row(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """§26.2's presigned upload: the bytes never cross this process (§4.3)."""
    response = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_201_CREATED
    body = response.json()
    assert body["ingest_status"] == IngestStatus.PENDING.value
    assert body["mime"] == PDF

    async with database_from.session() as session:
        stored = await session.get(Attachment, uuid.UUID(body["id"]))

    assert stored is not None
    assert stored.owner_user_id == student
    assert stored.sha256 == DIGEST
    assert stored.storage_key == content_addressed_key(StoragePrefix.ATTACHMENT, DIGEST)


async def test_the_storage_key_is_the_content_address(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§32.22: two students uploading the same PDF share one object.

    The key is derived from the content and is therefore **not** an authorization boundary —
    which is why the ownership check lives on the row rather than on the key.
    """
    first = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    assert first["id"]
    assert DIGEST in content_addressed_key(StoragePrefix.ATTACHMENT, DIGEST)


async def test_a_type_the_registry_does_not_carry_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Reachable only by a client that ignored the capabilities endpoint."""
    response = await api.post(
        "/v1/attachments", json=_body(mime="video/mp4"), headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["code"] == ErrorCode.ATTACHMENT_REJECTED.value


async def test_a_type_this_deployment_cannot_process_is_refused(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """§32.44 at the upload endpoint: one answer for what is offered and what is accepted, so
    a client cannot be offered a type the endpoint would then refuse."""
    response = await api.post(
        "/v1/attachments",
        json=_body(filename="lecture.mp3", mime=MP3, bytes=1_000_000),
        headers=bearer(TOKEN),
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["error"]["code"] == ErrorCode.ATTACHMENT_REJECTED.value


async def test_a_file_over_its_cap_is_refused_with_the_cap_in_details(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The number is machine-readable rather than inside the copy, for the reason §18.8's
    block puts its reset instant in `details`."""
    response = await api.post(
        "/v1/attachments", json=_body(bytes=DOCUMENT_MAX_BYTES + 1), headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    body = response.json()["error"]
    assert body["code"] == ErrorCode.ATTACHMENT_TOO_LARGE.value
    assert body["details"]["max_bytes"] == DOCUMENT_MAX_BYTES


async def test_a_malformed_digest_fails_validation(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The object's key *is* its digest (§32.22); a key that is not one addresses nothing."""
    response = await api.post("/v1/attachments", json=_body(sha256="nope"), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.parametrize(
    "filename", ["", "   ", "\u200b\u2060", "\u200f"], ids=["none", "space", "unseen", "mark"]
)
async def test_a_file_with_no_visible_name_fails_validation(
    api: httpx2.AsyncClient, student: uuid.UUID, filename: str
) -> None:
    """The name is what a citation of the file is recognised by, so there has to be one."""
    response = await api.post(
        "/v1/attachments", json=_body(filename=filename), headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_an_upload_requires_a_verified_account(
    api: httpx2.AsyncClient, identity: StubIdentityProvider
) -> None:
    """§6.2's gate: an unverified account may sign in and see the product shell but may not
    consume credits."""
    identity.issue("unverified", email="new@example.com", email_verified=False)
    await api.get("/v1/me", headers=bearer("unverified"))

    response = await api.post("/v1/attachments", json=_body(), headers=bearer("unverified"))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["code"] == ErrorCode.EMAIL_UNVERIFIED.value


# --------------------------------------------------------------------------- metering ---


async def test_an_upload_is_admitted_where_the_student_is_present(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """§18.5's admission before work, made where the student is present so a refusal can
    name its binding window (§18.8). Nothing is taken for it: it is charged once it is read."""
    await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    async with database_from.session() as session:
        entries = list(
            (
                await session.execute(
                    select(CreditLedgerEntry).where(
                        CreditLedgerEntry.action == Action.ATTACHMENT_PROCESSING
                    )
                )
            ).scalars()
        )

    assert len(entries) == 1
    assert entries[0].status is LedgerStatus.RESERVED
    assert entries[0].charged_credits is None


async def test_a_message_worth_of_files_can_be_sent_at_once(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """Ten files is what the composer is told it may attach, so all ten are taken together
    (founder, 2026-12-25); one past them waits for a file to be read (§18.5)."""
    opened = [
        await api.post(
            "/v1/attachments",
            json=_body(filename=f"part-{part}.pdf", sha256=sha256_digest(bytes([part]))),
            headers=bearer(TOKEN),
        )
        for part in range(MAXIMUM_ATTACHMENTS_PER_MESSAGE + 1)
    ]

    assert [response.status_code for response in opened] == [
        *[status.HTTP_201_CREATED] * MAXIMUM_ATTACHMENTS_PER_MESSAGE,
        status.HTTP_429_TOO_MANY_REQUESTS,
    ]
    assert opened[-1].json()["error"]["code"] == ErrorCode.TOO_MANY_ACTIONS.value


async def test_a_refused_type_reserves_nothing(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """Nothing was stored and nothing was charged: the registry check precedes the
    reservation."""
    await api.post("/v1/attachments", json=_body(mime="video/mp4"), headers=bearer(TOKEN))

    async with database_from.session() as session:
        entries = list((await session.execute(select(CreditLedgerEntry))).scalars())

    assert entries == []


async def test_an_action_records_which_ledger_pays_for_it(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """§18.7's ledger, decided at admission and made durable.

    A **job** closes this action, minutes later, and its charge must land on the ledger that
    let it start — a window's charge taken from purchased credits would spend a purchase the
    student never needed.
    """
    await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    async with database_from.session() as session:
        entry = (await session.execute(select(CreditLedgerEntry))).scalars().one()

    assert entry.from_overage is False


# ------------------------------------------------------------------ content addressing ---


async def test_a_repeated_upload_of_the_same_bytes_returns_the_same_row(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """§26.3 asks for idempotency on every mutating, cost-incurring endpoint.

    Here the request body already carries a natural one — the digest identifies the upload —
    so a retried `POST` from a client that lost the response finds this student's existing row
    with no second row, no second reservation and no second ingestion.
    """
    first = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()
    second = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    assert first["id"] == second["id"]

    async with database_from.session() as session:
        rows = list((await session.execute(select(Attachment))).scalars())
        ledger = list((await session.execute(select(CreditLedgerEntry))).scalars())

    assert len(rows) == 1
    assert len(ledger) == 1


async def _fill_storage(
    database: Database,
    owner: uuid.UUID,
    total: int,
    *,
    ingested: IngestStatus = IngestStatus.READY,
) -> None:
    """Store `total` bytes for `owner` as rows of at most 1.9 GB — the column is 32-bit and
    no single upload approaches it."""
    async with database.session() as session:
        remaining = total
        while remaining > 0:
            size = min(remaining, 1_900_000_000)
            digest = sha256_digest(uuid.uuid4().bytes)
            session.add(
                Attachment(
                    id=uuid.uuid4(),
                    owner_user_id=owner,
                    filename="stored.pdf",
                    storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                    mime=PDF,
                    bytes=size,
                    sha256=digest,
                    ingest_status=ingested,
                )
            )
            remaining -= size


async def test_an_upload_past_the_storage_allowance_is_refused_before_it_is_admitted(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """Storage is billed monthly for as long as a file is kept, so its total is bounded —
    the same allowance on every tier, never an upgrade prompt (`eulen.accounts.storage`)."""
    allowance = load_settings(Environment.TEST).storage_allowance_bytes
    await _fill_storage(database_from, student, allowance - 100_000)

    response = await api.post("/v1/attachments", json=_body(bytes=240_000), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_413_CONTENT_TOO_LARGE
    error = response.json()["error"]
    assert error["code"] == ErrorCode.STORAGE_FULL.value
    assert error["details"] == {
        "allowance_bytes": allowance,
        "stored_bytes": allowance - 100_000,
    }
    async with database_from.session() as session:
        ledger = list((await session.execute(select(CreditLedgerEntry))).scalars())
    assert ledger == []


async def test_a_file_that_failed_takes_up_no_room(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """Nothing is kept of a file that could not be read, and a student has no way to delete
    the record of it: counted, enough failures would lock them out of uploading for good."""
    allowance = load_settings(Environment.TEST).storage_allowance_bytes
    await _fill_storage(database_from, student, allowance, ingested=IngestStatus.FAILED)

    response = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_201_CREATED


async def test_bytes_already_stored_count_once(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """Uploads are content-addressed: re-sending bytes the student already stores adds
    nothing, so it is never refused for room — even with the allowance spent."""
    first = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))
    assert first.status_code == status.HTTP_201_CREATED
    allowance = load_settings(Environment.TEST).storage_allowance_bytes
    await _fill_storage(database_from, student, allowance)

    again = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_201_CREATED
    assert again.json()["id"] == first.json()["id"]


async def test_two_students_uploading_the_same_file_get_two_rows(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    other_student: uuid.UUID,
    database_from: Database,
) -> None:
    """One object, two rows (§32.22).

    Ownership lives on the row, which is what makes sharing the object safe by construction
    rather than by policy.
    """
    mine = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()
    theirs = (await api.post("/v1/attachments", json=_body(), headers=bearer(OTHER_TOKEN))).json()

    assert mine["id"] != theirs["id"]

    async with database_from.session() as session:
        rows = list((await session.execute(select(Attachment))).scalars())

    assert len(rows) == 2
    assert len({row.storage_key for row in rows}) == 1


# ------------------------------------------------------------------- reading it back ---


async def test_an_attachment_is_readable_by_its_owner(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    created = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    response = await api.get(f"/v1/attachments/{created['id']}", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["filename"] == "lecture-07-slides.pdf"
    assert response.json()["ingest_status"] == IngestStatus.PENDING.value


async def test_an_attachment_that_does_not_exist_is_not_found(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    response = await api.get(f"/v1/attachments/{uuid.uuid4()}", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_another_students_attachment_is_not_found(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    other_student: uuid.UUID,
) -> None:
    """§32.21's tenant filter, on the route that issues a presigned read.

    `not_found` rather than a distinct refusal, so a prober learns nothing from which they got
    (§21.2) — the same reasoning §5.3's sign-in refusal follows.
    """
    theirs = (await api.post("/v1/attachments", json=_body(), headers=bearer(OTHER_TOKEN))).json()

    response = await api.get(f"/v1/attachments/{theirs['id']}", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_a_failed_ingestion_reports_its_reason(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """§7.7's visible state. A student watching a spinner become nothing is the failure
    §24.3's "never silence" exists to prevent."""
    identifier = uuid.uuid4()
    async with database_from.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename="broken.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, "c" * 64),
                mime=PDF,
                bytes=10,
                sha256="c" * 64,
                ingest_status=IngestStatus.FAILED,
                error_reason="type_rejected",
            )
        )

    body = (await api.get(f"/v1/attachments/{identifier}", headers=bearer(TOKEN))).json()

    assert body["ingest_status"] == IngestStatus.FAILED.value
    assert body["error_reason"] == "type_rejected"


async def test_a_ready_attachment_reports_its_page_count(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    """The source's page count rather than the number that parsed: a scan whose OCR failed on
    page 40 still has 120 pages, and a student told otherwise would be told something false
    about their own document."""
    identifier = uuid.uuid4()
    async with database_from.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename="textbook.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, "d" * 64),
                mime=PDF,
                bytes=10,
                sha256="d" * 64,
                ingest_status=IngestStatus.READY,
                ingest_engine="docling",
                page_count=120,
                ingested_at=datetime.now(UTC),
            )
        )

    body = (await api.get(f"/v1/attachments/{identifier}", headers=bearer(TOKEN))).json()

    assert body["page_count"] == 120
    assert body["error_reason"] is None


async def test_a_pending_attachment_carries_no_read_url(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """There is nothing stored to read yet, and a URL to an absent object is worse than
    none."""
    created = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    body = (await api.get(f"/v1/attachments/{created['id']}", headers=bearer(TOKEN))).json()

    assert body["url"] is None


# ------------------------------------------- with a bucket, and with a job queue ---


@pytest.fixture
def with_storage(api_app: FastAPI, object_storage_environment: dict[str, str]) -> ObjectStorage:
    """The running application, pointed at the real private bucket.

    The `test` profile configures no object storage, which is what makes the routes above
    exercise the honest no-bucket path. These cases need the other one — a presigned `PUT` is
    the whole of §26.2's upload contract, and a test that never issued one would leave it
    unverified.
    """
    from dataclasses import replace

    from eulen.chat.runtime import STATE_ATTRIBUTE as CHAT_STATE
    from eulen.chat.runtime import ChatRuntime

    runtime = getattr(api_app.state, CHAT_STATE)
    assert isinstance(runtime, ChatRuntime)
    storage = ObjectStorage(
        load_settings(Environment.TEST).model_copy(
            update={key.lower(): value for key, value in object_storage_environment.items()}
        )
    )
    setattr(api_app.state, CHAT_STATE, replace(runtime, storage=storage))
    return storage


class RecordingQueue:
    """A stand-in for the ARQ pool, recording what the route dispatched.

    A double for the *broker*, not for the route: what is asserted is that the upload
    endpoint hands the ingestion its attachment, its reservation and the student's language —
    and a real Redis-backed pool would answer that same question through a second process.
    """

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[str, ...]]] = []
        self.queues: list[str] = []

    async def enqueue_job(self, name: str, *arguments: str, _queue_name: str) -> None:
        self.jobs.append((name, arguments))
        self.queues.append(_queue_name)


@pytest.fixture
def queue(api_app: FastAPI) -> RecordingQueue:
    from dataclasses import replace

    from eulen.chat.runtime import STATE_ATTRIBUTE as CHAT_STATE
    from eulen.chat.runtime import ChatRuntime

    runtime = getattr(api_app.state, CHAT_STATE)
    assert isinstance(runtime, ChatRuntime)
    recorder = RecordingQueue()
    # The runtime's `queue` is typed to ARQ's pool; what the route needs of it is one
    # method, which is what makes a recorder a substitute rather than a stub of the route.
    setattr(api_app.state, CHAT_STATE, replace(runtime, queue=recorder))  # type: ignore[arg-type]
    return recorder


async def test_an_upload_returns_a_presigned_put_where_a_bucket_exists(
    api: httpx2.AsyncClient, student: uuid.UUID, with_storage: ObjectStorage
) -> None:
    """§26.2's presigned upload. The bytes never cross this process (§4.3), and land in a place
    of their own: a URL to the file's content address would let whoever declares a digest write
    over the copy everyone who uploaded that file shares (§32.22)."""
    digest = sha256_digest(f"a unique handout {uuid.uuid4()}".encode())

    body = (
        await api.post("/v1/attachments", json=_body(sha256=digest), headers=bearer(TOKEN))
    ).json()

    assert body["upload"]["method"] == "PUT"
    assert body["upload"]["headers"]["Content-Type"] == PDF
    assert staged_key(uuid.UUID(body["id"])) in body["upload"]["url"]
    assert digest not in body["upload"]["url"]


async def test_no_bucket_means_no_upload_url_rather_than_a_failure(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """The honest failure for a deployment that has not provisioned storage: the row exists,
    the ingestion job reports an upload that never arrived, and nothing 500s at the moment of
    asking."""
    body = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    assert body["upload"] is None


async def test_a_file_someone_else_uploaded_is_asked_for_like_any_other(
    api: httpx2.AsyncClient, student: uuid.UUID, with_storage: ObjectStorage
) -> None:
    """A digest is not a file. Told "no need to send it", someone who only knows the digest of
    another student's file would learn that it is here, and be given it to read (§21.3)."""
    data = f"another student's handout {uuid.uuid4()}".encode()
    key = await with_storage.put(StoragePrefix.ATTACHMENT, data, content_type=PDF)
    try:
        body = (
            await api.post(
                "/v1/attachments", json=_body(sha256=sha256_digest(data)), headers=bearer(TOKEN)
            )
        ).json()

        assert body["upload"] is not None
    finally:
        await with_storage.delete(key)


async def test_a_file_this_student_has_sent_needs_no_second_transfer(
    api: httpx2.AsyncClient, student: uuid.UUID, with_storage: ObjectStorage
) -> None:
    """A client that lost the response asks again, and is not made to send the file again."""
    data = f"a handout {uuid.uuid4()}".encode()
    request = _body(sha256=sha256_digest(data))
    first = (await api.post("/v1/attachments", json=request, headers=bearer(TOKEN))).json()
    key = await with_storage.put_named(StoragePrefix.TEMPORARY, first["id"], data, content_type=PDF)
    try:
        again = (await api.post("/v1/attachments", json=request, headers=bearer(TOKEN))).json()

        assert first["upload"] is not None
        assert (again["id"], again["upload"]) == (first["id"], None)
    finally:
        await with_storage.delete(key)


async def test_a_ready_attachment_carries_a_presigned_read_url(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    with_storage: ObjectStorage,
) -> None:
    """§4.3: every read is a short-lived presigned URL, issued **after** the ownership check.

    The signing is `data/objects.py`'s and the check is this route's, which is where §32.21
    puts every tenant filter.
    """
    identifier = uuid.uuid4()
    async with database_from.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=student,
                filename="ready.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, "f" * 64),
                mime=PDF,
                bytes=10,
                sha256="f" * 64,
                ingest_status=IngestStatus.READY,
                ingest_engine="docling",
                ingested_at=datetime.now(UTC),
            )
        )

    body = (await api.get(f"/v1/attachments/{identifier}", headers=bearer(TOKEN))).json()

    assert body["url"] is not None
    assert "X-Amz-Signature" in body["url"] or "Signature" in body["url"]


async def test_the_upload_dispatches_the_ingestion_with_what_it_needs(
    api: httpx2.AsyncClient, student: uuid.UUID, queue: RecordingQueue
) -> None:
    """The job closes the reservation the request opened, so it has to be handed its id. The
    student's own language rides along as a label of last resort for a file whose text says
    nothing of its own — never as a claim about the file (§22.1)."""
    created = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    assert len(queue.jobs) == 1
    name, arguments = queue.jobs[0]
    assert name == INGEST_ATTACHMENT_JOB
    assert arguments[0] == created["id"]
    assert uuid.UUID(arguments[1]) is not None
    assert arguments[2] in {"en", "ar"}
    # §24.1's long-running class, named rather than left to ARQ's own `arq:queue` default:
    # no Eulen worker consumes that, so an unnamed dispatch never runs (§24.2).
    assert queue.queues == [JobQueue.LONG_RUNNING.value]


async def test_an_unreachable_broker_fails_the_row_and_returns_the_reservation(
    api: httpx2.AsyncClient, student: uuid.UUID, api_app: FastAPI, database_from: Database
) -> None:
    """The request still succeeds — the attachment's own state is what tells the student
    (§7.7) — but that state is `failed`, not `pending`. Nothing sweeps a pending attachment
    back into the queue and the row holds a reservation, so the regression left an upload that
    would never ingest with its credits spent. It is failed as `not_dispatched` and the
    reservation is returned in full (§18.5). A real pool against a port nothing listens on."""
    from dataclasses import replace

    from eulen.chat.runtime import STATE_ATTRIBUTE as CHAT_STATE
    from eulen.chat.runtime import ChatRuntime

    runtime = getattr(api_app.state, CHAT_STATE)
    assert isinstance(runtime, ChatRuntime)
    setattr(
        api_app.state,
        CHAT_STATE,
        replace(runtime, queue=unreachable_broker()),
    )

    response = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_201_CREATED
    body = response.json()
    assert body["ingest_status"] == IngestStatus.FAILED.value
    assert body["error_reason"] == "not_dispatched"
    assert body["upload"] is None
    read = await api.get(f"/v1/attachments/{body['id']}", headers=bearer(TOKEN))
    assert read.json()["ingest_status"] == IngestStatus.FAILED.value
    async with database_from.session() as session:
        entry = (await session.execute(select(CreditLedgerEntry))).scalars().one()
    assert entry.status is LedgerStatus.RELEASED


async def test_a_late_dispatch_failure_leaves_a_file_sent_again_to_its_own_job(
    api: httpx2.AsyncClient, student: uuid.UUID, queue: RecordingQueue, database_from: Database
) -> None:
    """The queue took so long to refuse that the upload had failed and been sent again. The row is
    `pending` for that request now, whose job is on its way."""
    newer = reading_for(uuid.uuid4())

    async def refused(name: str, *arguments: str, _queue_name: str) -> None:
        async with database_from.session() as session:
            row = await session.get(Attachment, uuid.UUID(arguments[0]))
            assert row is not None
            row.ingest_engine = newer
        raise OSError("the queue went away")

    queue.enqueue_job = refused  # type: ignore[method-assign]

    await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    async with database_from.session() as session:
        row = (await session.execute(select(Attachment))).scalars().one()
        entry = (await session.execute(select(CreditLedgerEntry))).scalars().one()
    assert (row.ingest_status, row.error_reason) == (IngestStatus.PENDING, None)
    assert row.ingest_engine == newer
    assert entry.status is LedgerStatus.RELEASED


async def test_a_request_that_breaks_after_its_admission_closes_it(
    api: httpx2.AsyncClient, student: uuid.UUID, queue: RecordingQueue, database_from: Database
) -> None:
    """The action is a worker's to close only once a worker has the job. Until then every way
    out of the request closes it: left open, it would count as an upload still running for a
    file nobody will read."""

    async def broken(name: str, *arguments: str, _queue_name: str) -> None:
        raise RuntimeError("a defect")

    queue.enqueue_job = broken  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    async with database_from.session() as session:
        entry = (await session.execute(select(CreditLedgerEntry))).scalars().one()
    assert entry.status is LedgerStatus.RELEASED


# ------------------------------------------------------------- a failed upload retries ---


async def _fail(database: Database, identifier: uuid.UUID, reason: str) -> None:
    async with database.session() as session:
        stored = await session.get(Attachment, identifier)
        assert stored is not None
        stored.ingest_status = IngestStatus.FAILED
        stored.error_reason = reason


@pytest.mark.parametrize(
    "reason",
    [
        "not_dispatched",
        "insufficient_credits",
        "interrupted",
        "upload_not_received",
        "parse_failed",
    ],
)
async def test_a_failed_upload_is_retried_by_uploading_the_same_bytes_again(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    queue: RecordingQueue,
    reason: str,
) -> None:
    """Returning the dead row made every failure permanent: a transient one left a student
    unable to ever ingest those exact bytes, and the file is the one thing they cannot change.

    The row — and so the document id it aliases — is reused, a fresh hold is taken and a fresh
    job is dispatched.
    """
    first = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()
    await _fail(database_from, uuid.UUID(first["id"]), reason)

    again = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    assert again.status_code == status.HTTP_201_CREATED
    body = again.json()
    assert body["id"] == first["id"]
    assert body["ingest_status"] == IngestStatus.PENDING.value
    assert body["error_reason"] is None
    assert len(queue.jobs) == 2
    async with database_from.session() as session:
        rows = list((await session.execute(select(Attachment))).scalars())
        ledger = list((await session.execute(select(CreditLedgerEntry))).scalars())
    assert len(rows) == 1
    assert len(ledger) == 2  # one hold per attempt; the first was released with the failure


async def test_a_pending_or_ready_upload_is_still_returned_not_re_ingested(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database, queue: RecordingQueue
) -> None:
    """Only a *failed* row is retried: a client that lost a response must not start a second
    ingestion of a file that is being read or has been."""
    first = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    again = (await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))).json()

    assert again["id"] == first["id"]
    assert len(queue.jobs) == 1


@pytest.fixture
def offers_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry of a deployment with an OCR engine, which this one has none of."""
    monkeypatch.setattr(IngestionRuntime, "accepted_types", lambda _: ACCEPTED_TYPES)


async def _shown_unread(
    api: httpx2.AsyncClient, database: Database, queue: RecordingQueue
) -> dict[str, object]:
    """A picture whose text could not be read, as ingestion leaves it: its body, as first sent."""
    body = _body(mime="image/png", filename="heart.png")
    sent = (await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))).json()
    async with database.session() as session:
        row = await session.get(Attachment, uuid.UUID(sent["id"]))
        assert row is not None
        row.ingest_status, row.ingest_engine = IngestStatus.READY, ""
    queue.jobs.clear()
    return body


@pytest.mark.usefixtures("offers_pictures")
async def test_a_picture_shown_without_its_text_is_read_again_when_it_is_sent_again(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database, queue: RecordingQueue
) -> None:
    """It stays ready while it is, so the message that holds it still shows it, and sending it a
    third time meanwhile starts no second reading."""
    body = await _shown_unread(api, database_from, queue)

    again = await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    third = await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))

    for answer in (again, third):
        assert answer.status_code == status.HTTP_201_CREATED
        assert answer.json()["ingest_status"] == IngestStatus.READY.value
        assert answer.json()["upload"] is None
    assert len(queue.jobs) == 1


@pytest.mark.usefixtures("offers_pictures")
@pytest.mark.parametrize("refused", [True, False], ids=["not-admitted", "no-broker"])
async def test_a_picture_that_cannot_be_read_again_now_is_answered_as_it_is(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    queue: RecordingQueue,
    monkeypatch: pytest.MonkeyPatch,
    refused: bool,
) -> None:
    """It can still be sent and shown, and the next time it is sent it is tried again."""
    body = await _shown_unread(api, database_from, queue)

    async def unreachable(name: str, *arguments: str, _queue_name: str) -> None:
        raise ConnectionError

    with monkeypatch.context() as patched:
        if refused:

            async def refuse(*_: object, **__: object) -> None:
                raise errors.too_many_actions()

            patched.setattr(CreditService, "reserve", refuse)
        else:
            patched.setattr(queue, "enqueue_job", unreachable)
        answer = await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))

    assert answer.status_code == status.HTTP_201_CREATED
    assert answer.json()["ingest_status"] == IngestStatus.READY.value
    assert answer.json()["error_reason"] is None
    assert queue.jobs == []
    await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    assert len(queue.jobs) == 1


# ------------------------------------- a failed upload whose first job is delivered again ---


class _HeldOcr(_BrokenOcr):
    """The billed engine, holding its second reading open until it is let go."""

    def __init__(self) -> None:
        super().__init__(reads=9)
        self.reading = threading.Event()
        self.finish = threading.Event()

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        if self.calls == 1 and not self.reading.is_set():
            self.reading.set()
            assert self.finish.wait(30)
        return super().recognise(images, language=language)


async def _deliver(ingestor: UploadIngestor, identifier: uuid.UUID, action: uuid.UUID) -> str:
    return await UploadJob(ingestor=ingestor, database=ingestor.database).run(
        identifier,
        action,
        language="en",
        waited=0,
        final_attempt=True,
        requeue=_never_requeued,
    )


async def _under_way(job: asyncio.Task[str], engine: _HeldOcr) -> None:
    """Return once `job` is reading the file, or has ended without."""
    while not job.done() and not engine.reading.is_set():
        await asyncio.sleep(0.01)


async def _failed_but_open(
    api: httpx2.AsyncClient,
    database: Database,
    queue: RecordingQueue,
    ingestor: UploadIngestor,
    picture: bytes,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An upload that was read, then failed, and whose worker died before it closed the action,
    sent again: the row, the first action and the second."""
    body = _body(
        mime="image/png",
        filename="heart.png",
        bytes=len(picture),
        sha256=sha256_digest(picture),
    )
    await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    identifier, first = (uuid.UUID(argument) for argument in queue.jobs[0][1][:2])
    ingestor.storage.objects[staged_key(identifier)] = picture  # type: ignore[attr-defined]

    async def lost(*_: object, **__: object) -> None:
        raise OSError("the database went away")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(UploadIngestor, "_write", lost)
        patched.setattr(UploadMetering, "close", lost)
        with pytest.raises(OSError, match="went away"):
            await _deliver(ingestor, identifier, first)

    again = await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    assert again.json()["ingest_status"] == IngestStatus.PENDING.value
    return identifier, first, uuid.UUID(queue.jobs[1][1][1])


async def _charges(database: Database, *actions: uuid.UUID) -> list[Decimal | None]:
    return [(await _ledger_entry(database, action)).charged_credits for action in actions]


@pytest.mark.usefixtures("offers_pictures")
@pytest.mark.parametrize("order", ["first-then-second", "second-then-first", "after-the-second"])
async def test_a_file_sent_again_is_paid_for_once_however_its_first_job_comes_back(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    queue: RecordingQueue,
    metering: CreditService,
    order: str,
) -> None:
    """The queue delivers the first job again while the second waits, while it reads, and once it
    is done. The student sent the file again because the first reading failed, so only the second
    is theirs to pay for, and the file is not read a third time."""
    picture, engine = png(1200, 900), _HeldOcr()
    ingestor = _ingestor(
        database_from, FakeStorage(), metering, pipeline=_image_pipeline(engine)
    ).core
    identifier, first, second = await _failed_but_open(api, database_from, queue, ingestor, picture)

    if order == "after-the-second":
        engine.finish.set()
        assert await _deliver(ingestor, identifier, second) == "ready"
        assert await _deliver(ingestor, identifier, first) == "ready"
    else:
        earlier, later = (first, second) if order == "first-then-second" else (second, first)
        running = asyncio.create_task(_deliver(ingestor, identifier, earlier))
        await _under_way(running, engine)
        overlapping = asyncio.create_task(_deliver(ingestor, identifier, later))
        await asyncio.wait((running, overlapping), return_when=asyncio.FIRST_COMPLETED)
        engine.finish.set()
        await asyncio.gather(running, overlapping)

    assert await _charges(database_from, first, second) == [Decimal(0), PAGE_CREDITS]
    assert engine.calls == 2, "read once for each time it was sent"
    assert (await _picture_state(database_from, identifier))[0] is IngestStatus.READY


@pytest.mark.usefixtures("offers_pictures")
@pytest.mark.parametrize("claimed", [False, True], ids=["waiting", "being-read"])
async def test_the_first_job_of_a_file_sent_again_does_not_fail_it(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    queue: RecordingQueue,
    metering: CreditService,
    claimed: bool,
) -> None:
    """Its action is closed, so it ends the upload it was for. That is no longer this one: a
    student told that it failed would send it a third time."""
    picture = png(1200, 900)
    ingestor = _ingestor(
        database_from, FakeStorage(), metering, pipeline=_image_pipeline(_HeldOcr())
    ).core
    identifier, first, second = await _failed_but_open(api, database_from, queue, ingestor, picture)
    async with database_from.session() as session:
        await metering.release_by_id(
            session,
            await resolve_subscription(session, student),
            reservation_id=first,
            at=datetime.now(UTC),
        )
    if claimed:
        await ingestor.store.claim(identifier, second)

    assert await _deliver(ingestor, identifier, first) == "failed"

    async with database_from.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        expected = IngestStatus.PROCESSING if claimed else IngestStatus.PENDING
        assert (row.ingest_status, row.error_reason) == (expected, None)


# ------------------------------------------------------------ an uploaded paper's references ---


async def test_sending_a_failed_file_again_keeps_what_its_first_reading_may_have_cost(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database, queue: RecordingQueue
) -> None:
    """The worker died with a page out for reading: nobody saw what it cost, so the most it can
    have cost stays on the action's record as Eulen's (§32.108)."""
    sent = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))
    first = uuid.UUID(queue.jobs[0][1][1])
    async with database_from.session() as session:
        await open_exposure(
            session,
            identifier=uuid.uuid4(),
            user_id=student,
            reservation_id=first,
            credits_bound=PAGE_CREDITS,
            absorbed=False,
        )
    await _fail(database_from, uuid.UUID(sent.json()["id"]), "interrupted")

    await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))

    entry = await _ledger_entry(database_from, first)
    assert (entry.status, entry.charged_credits) == (LedgerStatus.RELEASED, Decimal(0))
    assert entry.unaccounted_credits == PAGE_CREDITS


async def test_a_file_sent_again_as_its_reading_ends_is_answered_as_read(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database, queue: RecordingQueue
) -> None:
    """A job delivered again is marking the failed upload ready. The request waits for that, and
    neither has the file read again nor takes the row back to `pending`."""
    sent = await api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))
    identifier = uuid.UUID(sent.json()["id"])
    await _fail(database_from, identifier, "interrupted")

    async with database_from.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        row.ingest_status, row.ingest_engine = IngestStatus.READY, "docling"
        await session.flush()
        again = asyncio.create_task(
            api.post("/v1/attachments", json=_body(), headers=bearer(TOKEN))
        )
        await until_waiting_on_a_lock(database_from)

    assert (await again).json()["ingest_status"] == IngestStatus.READY.value
    assert len(queue.jobs) == 1


class _LostOcr(_HeldOcr):
    """The billed engine, holding its first reading open until it is let go, and then failing it."""

    def __init__(self) -> None:
        super().__init__()
        self.lost = False

    def recognise(
        self, images: Sequence[PageImage], *, language: str | None = None
    ) -> ParsedDocument:
        if not self.lost:
            self.lost = True
            self.reading.set()
            assert self.finish.wait(30)
            raise DocumentParseError(self.name, "HttpResponseError (503)")
        return super().recognise(images, language=language)


@pytest.mark.usefixtures("offers_pictures")
async def test_a_picture_shown_without_its_text_leaves_the_copy_a_newer_job_needs(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    queue: RecordingQueue,
    metering: CreditService,
) -> None:
    """The first job was delivered twice: one delivery ended the upload as failed, the student sent
    it again, and the other then ended without the picture's text. The upload is not its own any
    more: it takes neither the row nor the file, and is paid nothing."""
    picture, engine = png(1200, 900), _LostOcr()
    ingestor = _ingestor(
        database_from, FakeStorage(), metering, pipeline=_image_pipeline(engine)
    ).core
    body = _body(
        mime="image/png",
        filename="heart.png",
        bytes=len(picture),
        sha256=sha256_digest(picture),
    )
    await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    identifier, first = (uuid.UUID(argument) for argument in queue.jobs[0][1][:2])
    staged = staged_key(identifier)
    ingestor.storage.objects[staged] = picture  # type: ignore[attr-defined]
    running = asyncio.create_task(_deliver(ingestor, identifier, first))
    await _under_way(running, engine)
    await ingestor.store.mark_failed(identifier, IngestErrorReason.INTERRUPTED, first)
    await api.post("/v1/attachments", json=body, headers=bearer(TOKEN))
    second = uuid.UUID(queue.jobs[1][1][1])

    engine.finish.set()
    ended = await running

    async with database_from.session() as session:
        row = await session.get(Attachment, identifier)
        assert row is not None
        assert row.ingest_status is IngestStatus.PENDING
    assert staged in ingestor.storage.objects  # type: ignore[attr-defined]
    assert ended == "failed"

    assert await _deliver(ingestor, identifier, second) == "ready"
    assert await _charges(database_from, first, second) == [Decimal(0), PAGE_CREDITS]


async def _paper(database: Database, owner: uuid.UUID, *, references: bool) -> uuid.UUID:
    identifier = uuid.uuid4()
    digest = uuid.uuid4().hex * 2
    async with database.session() as session:
        session.add(
            Attachment(
                id=identifier,
                owner_user_id=owner,
                filename="paper.pdf",
                storage_key=content_addressed_key(StoragePrefix.ATTACHMENT, digest),
                mime=PDF,
                bytes=10,
                sha256=digest,
                ingest_status=IngestStatus.READY,
            )
        )
        await session.flush()
        session.add(
            CorpusDocument(
                id=identifier,
                kind=DocumentKind.USER_UPLOAD,
                title="paper.pdf",
                language="en",
                owner_user_id=owner,
                born_digital=True,
            )
        )
        await session.flush()
        if references:
            session.add(
                CorpusDocumentReferences(
                    document_id=identifier,
                    entries=[
                        {
                            "title": "Attention is all you need",
                            "authors": ["Vaswani, A."],
                            "year": "2017",
                            "journal": "NeurIPS",
                            "doi": "10.5555/3295222.3295349",
                            "raw": "Vaswani A. Attention is all you need. NeurIPS 2017.",
                        }
                    ],
                )
            )
    return identifier


@pytest.mark.parametrize(
    ("format_", "media_type", "marker"),
    [
        ("json", "application/json", '"Attention is all you need"'),
        ("bibtex", "application/x-bibtex", "@article"),
        ("ris", "application/x-research-info-systems", "TY  - "),
    ],
)
async def test_a_papers_references_are_exported_in_the_format_asked_for(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    database_from: Database,
    format_: str,
    media_type: str,
    marker: str,
) -> None:
    """Extracted and discarded, the reference lane was a cost with no product (§16.4, §32.13)."""
    paper = await _paper(database_from, student, references=True)

    response = await api.get(
        f"/v1/attachments/{paper}/references?format={format_}", headers=bearer(TOKEN)
    )

    assert response.status_code == status.HTTP_200_OK, response.text
    assert response.headers["content-type"].startswith(media_type)
    assert marker in response.text


async def test_a_file_with_no_references_has_nothing_to_export(
    api: httpx2.AsyncClient, student: uuid.UUID, database_from: Database
) -> None:
    paper = await _paper(database_from, student, references=False)

    response = await api.get(f"/v1/attachments/{paper}/references", headers=bearer(TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND


async def test_another_students_references_are_not_found(
    api: httpx2.AsyncClient,
    student: uuid.UUID,
    other_student: uuid.UUID,
    database_from: Database,
) -> None:
    paper = await _paper(database_from, student, references=True)

    response = await api.get(f"/v1/attachments/{paper}/references", headers=bearer(OTHER_TOKEN))

    assert response.status_code == status.HTTP_404_NOT_FOUND
