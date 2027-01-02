"""The files a program brings (§16.7): a key's own, and nobody else's.

Whoever holds a key may not be its owner. So a key never learns what its owner has uploaded, in the
app or with another key, and the app never opens what a key brought. The upload form is read here
too, by a parser of Eulen's own, which is held to the shape the protocols' clients send.
"""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from typing import Any, Final

import httpx2
import openai
import pytest
from fastapi import Request
from sqlalchemy import select

from eulen.accounts.storage import stored_bytes
from eulen.chat import attachment_router, kit_threads
from eulen.chat.attachments import Attachment, MessageAttachment
from eulen.chat.ingestion import AttachmentStore
from eulen.chat.models import Thread
from eulen.data.objects import StoragePrefix, sha256_digest
from eulen.kit import asks, files
from eulen.kit.envelopes import RefusedError
from eulen.knowledge import corpus
from eulen.knowledge.models import CorpusDocument, DocumentKind
from tests.conftest import bearer, until_waiting_on_a_lock
from tests.eulen.chat.conftest import InlineQueue
from tests.eulen.kit.conftest import TOKEN, Kit, admitted
from tests.eulen.kit.test_answers import LONG, script_council, script_draft
from tests.eulen.kit.test_surface import ANSWER, NOTES, QUESTION, _prompt

OWNERS_NAME: Final = "Zainab Haddad - private.txt"


async def in_the_app(kit: Kit, api: httpx2.AsyncClient, name: str, content: bytes) -> str:
    """The owner uploads a file in the app, and it is read."""
    answer = await api.post(
        "/v1/attachments",
        json={
            "filename": name,
            "mime": "text/plain",
            "bytes": len(content),
            "sha256": sha256_digest(content),
        },
        headers=bearer(TOKEN),
    )
    assert answer.status_code < 300, answer.text
    await kit.bucket.put(StoragePrefix.ATTACHMENT, content, content_type="text/plain")
    await InlineQueue.settle()
    return str(answer.json()["id"])


async def upload(kit: Kit, name: str = "notes.txt", content: bytes = NOTES) -> Any:
    made = await kit.openai.files.create(file=(name, content, "text/plain"), purpose="user_data")
    await InlineQueue.settle()
    return made


def naming(identifier: str) -> Any:
    return [
        {
            "role": "user",
            "content": [
                {"type": "input_file", "file_id": identifier},
                {"type": "input_text", "text": QUESTION},
            ],
        }
    ]


async def another_key(kit: Kit, api: httpx2.AsyncClient, **options: Any) -> dict[str, str]:
    made = await api.post("/v1/kit/keys", json={"name": "B", **options}, headers=bearer(TOKEN))
    assert made.status_code == 201, made.text
    return {"authorization": f"Bearer {made.json()['secret']}"}


class TestWhose:
    async def test_the_owners_same_file_is_not_given_away(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        own = await in_the_app(kit, api, OWNERS_NAME, NOTES)
        made = await upload(kit, "x.txt")
        assert made.filename == "x.txt"
        assert made.id != asks.file_id(uuid.UUID(own))
        await kit.openai.responses.create(model="eulen", input=naming(made.id))
        assert "Zainab" not in _prompt(kit)

    @pytest.mark.parametrize("knows_me", [False, True])
    async def test_the_owners_files_cannot_be_named(
        self, kit: Kit, api: httpx2.AsyncClient, knows_me: bool
    ) -> None:
        own = asks.file_id(uuid.UUID(await in_the_app(kit, api, OWNERS_NAME, NOTES)))
        headers = await another_key(kit, api, knows_me=knows_me)
        assert (await kit.http.get(f"/kit/v1/files/{own}", headers=headers)).status_code == 404
        assert (await kit.http.delete(f"/kit/v1/files/{own}", headers=headers)).status_code == 404
        for experience in ("eulen", "eulen-writer"):
            answer = await kit.http.post(
                "/kit/v1/responses",
                headers=headers,
                json={"model": experience, "input": naming(own)},
            )
            assert answer.status_code == 400
            assert "no file with this id" in answer.json()["error"]["message"]
            assert "Zainab" not in answer.text

    async def test_nor_another_keys(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        made = await upload(kit, "key-a.txt")
        headers = await another_key(kit, api)
        path = f"/kit/v1/files/{made.id}"
        assert (await kit.http.get(path, headers=headers)).status_code == 404
        assert (await kit.http.delete(path, headers=headers)).status_code == 404
        same = await kit.http.post(
            "/kit/v1/files", headers=headers, files={"file": ("z.txt", NOTES, "text/plain")}
        )
        assert same.json()["filename"] == "z.txt"
        assert same.json()["id"] != made.id

    async def test_one_key_sending_the_same_bytes_again_has_one_file(self, kit: Kit) -> None:
        first, again = await upload(kit), await upload(kit, "other-name.txt")
        assert again.id == first.id

    async def test_an_upload_names_it_anew_and_an_inline_file_does_not(self, kit: Kit) -> None:
        first = await upload(kit, "first.txt")
        again = await upload(kit, "ثانٍ.txt")
        assert (again.id, again.filename) == (first.id, "ثانٍ.txt")
        data = base64.b64encode(NOTES).decode()
        inline: Any = {
            "type": "input_file",
            "filename": "inline.txt",
            "file_data": f"data:text/plain;base64,{data}",
        }
        asked = {"role": "user", "content": [inline, {"type": "input_text", "text": QUESTION}]}
        body = {"model": "eulen", "input": [asked]}
        sent = await kit.http.post("/kit/v1/responses", headers=kit.headers, json=body)
        assert sent.status_code == 200, sent.text
        assert (await kit.openai.files.retrieve(first.id)).filename == "ثانٍ.txt"
        async with kit.runtime.database.session() as session:
            assert await session.scalar(select(CorpusDocument.title)) == "ثانٍ.txt"

    async def test_a_new_name_waits_for_the_document_being_written_and_then_names_it(
        self, kit: Kit
    ) -> None:
        kit.worker.hold()
        first = await upload(kit, "first.txt")
        identifier = uuid.UUID(hex=first.id.removeprefix(asks.FILE_PREFIX))
        database = kit.runtime.database
        async with database.session() as session:
            standing = await AttachmentStore(database).standing(session, identifier)
            assert standing is not None and standing.title == "first.txt"
            renaming = asyncio.create_task(upload(kit, "second.txt"))
            await until_waiting_on_a_lock(database)
            await corpus.add_document(
                session,
                kind=DocumentKind.USER_UPLOAD,
                title=standing.title,
                language="en",
                licence_cleared_at=None,
                owner_user_id=kit.user_id,
                document_id=identifier,
            )
        assert (await renaming).filename == "second.txt"
        async with database.session() as session:
            assert await session.scalar(select(CorpusDocument.title)) == "second.txt"

    async def test_a_long_new_name_is_cut_in_the_title_as_a_first_one_is(self, kit: Kit) -> None:
        name = f"{'n' * 240}.txt"
        await upload(kit, "first.txt")
        assert (await upload(kit, name)).filename == name
        async with kit.runtime.database.session() as session:
            assert await session.scalar(select(CorpusDocument.title)) == "n" * 200


class TestTheList:
    """What a key has sent, so that it can be deleted, in both protocols' pages."""

    async def _five(self, kit: Kit) -> list[str]:
        return [(await upload(kit, f"{n}.txt", f"File {n}.".encode())).id for n in range(5)]

    async def test_in_one_protocol(self, kit: Kit, api: httpx2.AsyncClient) -> None:
        await in_the_app(kit, api, OWNERS_NAME, NOTES)
        other = await another_key(kit, api)
        made = await self._five(kit)
        assert (await kit.http.get("/kit/v1/files", headers=other)).json()["data"] == []
        found = [file async for file in kit.openai.files.list()]
        assert [file.id for file in found] == made[::-1]
        assert found[0].filename == "4.txt"
        for order, expected in (("asc", made), ("desc", made[::-1])):
            pages = kit.openai.files.list(limit=2, order=order)  # type: ignore[arg-type]
            assert [file.id async for file in pages] == expected
            page = await pages
            assert page.has_more and len(page.data) == 2
        after = await kit.openai.files.list(after=made[1])
        assert [file.id for file in after.data] == [made[0]]
        assert [file.id async for file in kit.openai.files.list(purpose="user_data")] == made[::-1]

    async def test_in_the_other(self, kit: Kit) -> None:
        made = await self._five(kit)
        pages = kit.anthropic.files.list(limit=2)
        assert [file.id async for file in pages] == made[::-1]
        named = await kit.anthropic.files.list(ids=[made[3], made[0], asks.file_id(uuid.uuid4())])
        assert [file.id for file in named.data] == [made[3], made[0]]
        for cursor, expected in (("after_id", made[:2][::-1]), ("before_id", made[3:][::-1])):
            older = await kit.http.get(
                f"/kit/v1/files?{cursor}={made[2]}&limit=2", headers=self._messages(kit)
            )
            assert [file["id"] for file in older.json()["data"]] == expected
            assert older.json()["first_id"] == expected[0]
            assert older.json()["has_more"] is False

    async def test_can_be_deleted_as_it_is_read(self, kit: Kit) -> None:
        await self._five(kit)
        async for file in kit.anthropic.files.list(limit=2):
            await kit.anthropic.files.delete(file.id)
        assert (await kit.anthropic.files.list()).data == []

    @pytest.mark.parametrize(
        ("query", "param", "messages"),
        [
            ("limit=0", "limit", False),
            ("limit=10001", "limit", False),
            ("after=file-none", "after", False),
            (f"after=file-{'0' * 32}", "after", False),
            ("purpose=assistants", "purpose", False),
            ("order=newest", "order", False),
            ("limit=1001", "limit", True),
            ("page=elsewhere", "page", True),
            (f"before_id=file-{'0' * 32}", "before_id", True),
            ("page=page_1_2&after_id=x", "after_id", True),
        ],
    )
    async def test_refuses_what_it_cannot_honour(
        self, kit: Kit, query: str, param: str, messages: bool
    ) -> None:
        refused = await kit.http.get(
            f"/kit/v1/files?{query}", headers=self._messages(kit) if messages else kit.headers
        )
        assert refused.status_code == 400, refused.text
        error = refused.json()["error"]
        assert error["message"].startswith(f"{param}:") if messages else error["param"] == param

    def _messages(self, kit: Kit) -> dict[str, str]:
        return kit.headers | {"anthropic-version": "2023-06-01"}


class TestGivingUp:
    async def _stored(self, kit: Kit) -> int:
        async with kit.runtime.database.session() as session:
            return sum((await stored_bytes(session, kit.user_id)).values())

    async def test_a_file_is_deleted_for_good(self, kit: Kit) -> None:
        made = await upload(kit)
        answered = await kit.openai.responses.create(model="eulen", input=naming(made.id))
        assert await self._stored(kit) == len(NOTES)

        gone = await kit.openai.files.delete(made.id)

        assert (gone.id, gone.object, gone.deleted) == (made.id, "file", True)
        assert await self._stored(kit) == 0
        assert kit.bucket.objects == {}
        async with kit.runtime.database.session() as session:
            for table in (Attachment, MessageAttachment, CorpusDocument):
                assert (await session.scalars(select(table))).all() == []
        for again in (kit.openai.files.retrieve, kit.openai.files.delete):
            with pytest.raises(openai.NotFoundError):
                await again(made.id)
        assert (await kit.openai.responses.retrieve(answered.id)).output_text == ANSWER
        going_on = await kit.openai.responses.create(
            model="eulen", input="And then?", previous_response_id=answered.id
        )
        assert going_on.output_text == ANSWER

    async def test_as_the_other_protocol_says_it(self, kit: Kit) -> None:
        made = await upload(kit)
        gone = await kit.http.delete(
            f"/kit/v1/files/{made.id}",
            headers={"x-api-key": kit.secret, "anthropic-version": "2023-06-01"},
        )
        assert gone.json() == {"id": made.id, "type": "file_deleted"}

    async def test_the_owners_copy_of_the_bytes_stays(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        own = await in_the_app(kit, api, OWNERS_NAME, NOTES)
        made = await upload(kit)
        await kit.openai.files.delete(made.id)
        assert list(kit.bucket.objects.values()) == [NOTES]
        read = await api.get(f"/v1/attachments/{own}", headers=bearer(TOKEN))
        assert read.json()["filename"] == OWNERS_NAME

    async def test_a_key_that_ends_gives_up_its_files(
        self, kit: Kit, api: httpx2.AsyncClient
    ) -> None:
        headers = await another_key(kit, api)
        await kit.http.post(
            "/kit/v1/files", headers=headers, files={"file": ("z.txt", b"kept", "text/plain")}
        )
        await upload(kit)
        await upload(kit, "more.txt", b"More notes.")
        ended = await api.delete(f"/v1/kit/keys/{kit.key_id}", headers=bearer(TOKEN))
        assert ended.status_code == 200, ended.text
        assert await self._stored(kit) == len(b"kept")
        assert list(kit.bucket.objects.values()) == [b"kept"]

    async def test_one_that_arrives_as_the_key_ends_is_not_kept(
        self, kit: Kit, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opening, go_on = asyncio.Event(), asyncio.Event()
        real = attachment_router.open_upload

        async def slow(*args: Any, **kwargs: Any) -> Any:
            opening.set()
            await go_on.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(files, "open_upload", slow)
        sending = asyncio.create_task(upload(kit))
        async with asyncio.timeout(20):
            await opening.wait()
        await api.delete(f"/v1/kit/keys/{kit.key_id}", headers=bearer(TOKEN))
        go_on.set()
        with pytest.raises(openai.AuthenticationError):
            await sending
        assert await self._stored(kit) == 0

    async def test_bytes_that_arrive_after_their_file_was_given_up_are_not_kept(
        self, kit: Kit, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = kit.bucket.put

        async def ended_first(*args: Any, **kwargs: Any) -> str:
            await api.delete(f"/v1/kit/keys/{kit.key_id}", headers=bearer(TOKEN))
            return await real(*args, **kwargs)

        monkeypatch.setattr(kit.bucket, "put", ended_first)
        with pytest.raises(openai.AuthenticationError):
            await upload(kit)
        assert kit.bucket.objects == {}

    @pytest.mark.parametrize("experience", ["eulen", *LONG])
    async def test_one_deleted_while_a_request_naming_it_is_admitted_is_not_found(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch, experience: str
    ) -> None:
        made = await upload(kit)
        before = await admitted(kit)
        real = kit_threads.open_kit_thread

        async def deleted_first(*args: Any, **kwargs: Any) -> Any:
            gone = await kit.http.delete(f"/kit/v1/files/{made.id}", headers=kit.headers)
            assert gone.status_code == 200
            return await real(*args, **kwargs)

        monkeypatch.setattr(kit_threads, "open_kit_thread", deleted_first)
        answer = await kit.http.post(
            "/kit/v1/responses",
            headers=kit.headers,
            json={"model": experience, "stream": True, "input": naming(made.id)},
        )
        assert answer.status_code == 404, answer.text
        assert await admitted(kit) == before
        async with kit.runtime.database.session() as session:
            assert (await session.scalars(select(Thread))).all() == []

    async def test_one_being_deleted_waits_for_the_request_that_names_it(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = await upload(kit)
        real = kit_threads.ask
        deleting: asyncio.Task[httpx2.Response] | None = None

        async def deleted_meanwhile(*args: Any, **kwargs: Any) -> Any:
            nonlocal deleting
            asked = await real(*args, **kwargs)
            deleting = asyncio.create_task(
                kit.http.delete(f"/kit/v1/files/{made.id}", headers=kit.headers)
            )
            await asyncio.sleep(0.5)
            assert not deleting.done()
            return asked

        monkeypatch.setattr(kit_threads, "ask", deleted_meanwhile)
        script_council(kit, ANSWER)
        answer = await kit.http.post(
            "/kit/v1/responses",
            headers=kit.headers,
            json={"model": "eulen-council", "stream": True, "input": naming(made.id)},
        )
        assert "response.completed" in answer.text
        assert deleting is not None
        assert (await deleting).status_code == 200
        assert await self._stored(kit) == 0


class TestTheForm:
    @pytest.mark.parametrize("name", ["ملاحظات.txt", 'a "quoted" name.txt', "back\\slash.txt"])
    async def test_a_name_comes_through_as_it_was_sent(self, kit: Kit, name: str) -> None:
        assert (await upload(kit, name)).filename == name

    async def test_an_arabic_name_gives_its_type(self, kit: Kit) -> None:
        answer = await kit.http.post(
            "/kit/v1/files",
            headers={"x-api-key": kit.secret, "anthropic-version": "2023-06-01"},
            files={"file": ("محاضرة.txt", NOTES, "application/octet-stream")},
        )
        assert answer.json()["filename"] == "محاضرة.txt"
        assert answer.json()["mime_type"] == "text/plain"

    @pytest.mark.parametrize(
        ("disposition", "name"),
        [
            ('filename="محاضرة.pdf"', "محاضرة.pdf"),
            ("filename*=UTF-8''%D9%85%D8%AD.pdf", "مح.pdf"),
            ("filename=\"x.pdf\"; filename*=UTF-8''%D9%85%D8%AD.pdf", "مح.pdf"),
            (r'filename="a \"b\".pdf"', 'a "b".pdf'),
            ('filename="a %22b%22.pdf"', 'a "b".pdf'),
            ('filename="a;b=c.pdf"', "a;b=c.pdf"),
        ],
    )
    def test_however_a_client_writes_it(self, disposition: str, name: str) -> None:
        raw = (
            f'--x\r\nContent-Disposition: form-data; name="file"; {disposition}\r\n'
            "Content-Type: application/pdf\r\n\r\nhi\r\n--x--\r\n"
        ).encode()
        form = files._form(raw, b"x")
        assert (form.filename, form.mime, form.content) == (name, "application/pdf", b"hi")

    @pytest.mark.parametrize(
        "raw",
        [
            b"--x\r\n\r\n\r\n\r\n" * 2_000_000 + b"--x--",
            b"--x\r\nContent-Disposition: form-data" + b";a" * 2_000_000 + b"\r\n\r\nhi\r\n--x--",
            b'--x\r\nContent-Disposition: form-data; name="file'
            + b';"' * 2_000_000
            + b"\r\n\r\nhi\r\n--x--",
            b"--x" * 2_000_000,
        ],
        ids=["parts", "a long header", "a quoted header", "boundaries"],
    )
    def test_a_form_made_to_be_slow_is_refused_at_once(self, raw: bytes) -> None:
        started = time.perf_counter()
        with pytest.raises(RefusedError):
            files._form(raw, b"x")
        assert time.perf_counter() - started < 1

    @pytest.mark.parametrize("boundary", ["", "x" * 71, "x\u00e9"])
    async def test_a_boundary_no_client_sends_is_refused(self, kit: Kit, boundary: str) -> None:
        answer = await kit.http.post(
            "/kit/v1/files",
            content=b"--x--",
            headers=[
                (b"authorization", f"Bearer {kit.secret}".encode()),
                (
                    b"content-type",
                    f'multipart/form-data; boundary="{boundary}"'.encode("latin-1"),
                ),
            ],
        )
        assert answer.status_code == 400, answer.text

    async def test_one_key_sends_only_so_many_at_once(
        self, kit: Kit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        go_on, real = asyncio.Event(), Request.body

        async def slow(self: Any) -> bytes:
            await go_on.wait()
            return await real(self)

        monkeypatch.setattr(Request, "body", slow)
        sending = [
            asyncio.create_task(upload(kit, f"{number}.txt", f"{number}".encode()))
            for number in range(files.MAX_RECEIVING)
        ]
        await asyncio.sleep(0.5)
        with pytest.raises(openai.RateLimitError) as refused:
            await upload(kit, "one-more.txt", b"one more")
        assert refused.value.code == "too_many_uploads"
        go_on.set()
        await asyncio.gather(*sending)
        assert (await upload(kit, "one-more.txt", b"one more")).filename == "one-more.txt"


async def test_work_written_from_files_names_only_the_keys_own(
    kit: Kit, api: httpx2.AsyncClient
) -> None:
    """The file's own name is what an answer calls it, never the name its owner gave the same
    bytes."""
    await in_the_app(kit, api, OWNERS_NAME, NOTES)
    made = await upload(kit, "mine.txt")
    script_council(kit, ANSWER)
    await kit.openai.responses.create(model="eulen-council", input=naming(made.id), background=True)
    await InlineQueue.settle()
    script_draft(kit, "Cells", "They divide.")
    await kit.openai.responses.create(model="eulen-writer", input=naming(made.id))
    for purpose in ("council_take", "agent_task"):
        sent = str(kit.model.bodies(purpose))
        assert "mine.txt" in sent and "Zainab" not in sent
