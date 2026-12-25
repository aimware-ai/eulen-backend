"""Adding a reference by its DOI or address, or by hand, and correcting one (§16.1, §32.137)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.external.works import (
    LookupFailure,
    Name,
    Work,
    WorkFinder,
    WorkKind,
    WorkLookupError,
)
from eulen.knowledge.models import CorpusChunk, CorpusDocument
from eulen.workspace.runtime import STATE_ATTRIBUTE
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.agent.conftest import signed_in
from tests.eulen.workspace.conftest import workspace_of

TOKEN = "reference-student"
OTHER = "reference-other"
FIELDS: dict[str, Any] = {
    "title": "Photosynthesis",
    "kind": "article",
    "authors": [{"given": "Omar", "family": "Nasser"}],
    "published_on": "2024-03",
    "venue": "Leaves",
}


class Finder:
    def __init__(self, answer: Work | LookupFailure) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def find(self, identifier: str) -> Work:
        self.asked.append(identifier)
        if isinstance(self.answer, LookupFailure):
            raise WorkLookupError(self.answer)
        return self.answer


def _finding(app: FastAPI, answer: Work | LookupFailure) -> Finder:
    finder = Finder(answer)
    runtime = replace(workspace_of(app), works=cast(WorkFinder, finder))
    setattr(app.state, STATE_ATTRIBUTE, runtime)
    return finder


@pytest.fixture
async def student(api: httpx2.AsyncClient, identity: StubIdentityProvider) -> uuid.UUID:
    return await signed_in(api, identity, TOKEN)


async def _add(api: httpx2.AsyncClient, **change: Any) -> httpx2.Response:
    return await api.post(
        "/v1/library/items/reference", json={**FIELDS, **change}, headers=bearer(TOKEN)
    )


async def test_a_lookup_answers_with_fields_and_saves_nothing(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    finder = _finding(
        api_app,
        Work(
            title="Photosynthesis",
            kind=WorkKind.ARTICLE,
            authors=(Name("Omar", "Nasser"),),
            published_on="2024-03",
            venue="Leaves",
            doi="10.1000/abc",
        ),
    )
    answered = await api.post(
        "/v1/references/lookup", json={"identifier": " 10.1000/abc "}, headers=bearer(TOKEN)
    )

    assert answered.status_code == 200, answered.text
    body = answered.json()
    assert (body["failure"], body["reference"]["doi"]) == (None, "10.1000/abc")
    assert finder.asked == ["10.1000/abc"]
    listed = await api.get("/v1/library/items", headers=bearer(TOKEN))
    assert listed.json() == []


async def test_a_lookup_that_finds_nothing_says_why(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    _finding(api_app, LookupFailure.NOT_FOUND)
    answered = await api.post(
        "/v1/references/lookup", json={"identifier": "10.1000/none"}, headers=bearer(TOKEN)
    )

    assert (answered.status_code, answered.json()) == (
        200,
        {"reference": None, "failure": "not_found"},
    )


async def test_a_reference_is_added_once_and_comes_back_when_removed(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    added = await _add(api)
    assert added.status_code == 201, added.text
    item = added.json()
    assert (item["kind"], item["reference"]["authors"]) == ("reference_import", ["Omar Nasser"])
    assert item["reference"]["fields"]["published_on"] == "2024-03"

    again = await _add(api, venue="Elsewhere")
    assert (again.status_code, again.json()["id"], again.json()["existing"]) == (
        200,
        item["id"],
        True,
    )
    assert again.json()["reference"]["venue"] == "Leaves"

    await api.delete(f"/v1/library/items/{item['id']}", headers=bearer(TOKEN))
    back = await _add(api)
    assert (back.status_code, back.json()["id"], back.json()["existing"]) == (
        200,
        item["id"],
        False,
    )


async def test_a_correction_replaces_the_fields_and_the_text_it_is_found_by(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    item = (await _add(api)).json()
    path = f"/v1/library/items/{item['id']}/reference"
    corrected = {**FIELDS, "title": "Photosynthesis in shade", "volume": "4"}
    del corrected["venue"]
    answered = await api.put(path, json=corrected, headers=bearer(TOKEN))

    assert answered.status_code == 200, answered.text
    body = answered.json()
    assert (body["id"], body["title"]) == (item["id"], "Photosynthesis in shade")
    assert (body["reference"]["fields"]["volume"], body["reference"]["venue"]) == ("4", None)
    async with workspace_of(api_app).database.session() as session:
        chunks = (
            await session.execute(
                select(CorpusChunk).where(CorpusChunk.document_id == uuid.UUID(item["id"]))
            )
        ).scalars()
        current = [chunk.text for chunk in chunks if chunk.superseded_at is None]
    assert len(current) == 1
    assert "in shade" in current[0]


async def test_a_corrected_doi_is_asked_of_its_registrant_as_an_added_one_is(
    api_app: FastAPI, api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    """A general repository's DOI does not say what it names, so only the registrant can."""

    class Registrant:
        async def resolve(self, ids: Sequence[str]) -> dict[str, bool]:
            return dict.fromkeys(ids, True)

    runtime = replace(workspace_of(api_app), preprints=cast(PreprintResolver, Registrant()))
    setattr(api_app.state, STATE_ATTRIBUTE, runtime)
    item = (await _add(api)).json()

    await api.put(
        f"/v1/library/items/{item['id']}/reference",
        json={**FIELDS, "doi": "10.5281/zenodo.23451666"},
        headers=bearer(TOKEN),
    )

    async with runtime.database.session() as session:
        document = await session.get(CorpusDocument, uuid.UUID(item["id"]))
    assert document is not None
    assert document.preprint is True


async def test_a_title_the_student_gave_the_item_is_kept(
    api: httpx2.AsyncClient, student: uuid.UUID
) -> None:
    item = (await _add(api)).json()
    await api.patch(
        f"/v1/library/items/{item['id']}", json={"title": "For week 3"}, headers=bearer(TOKEN)
    )
    answered = await api.put(
        f"/v1/library/items/{item['id']}/reference",
        json={**FIELDS, "title": "Another title"},
        headers=bearer(TOKEN),
    )

    assert answered.json()["title"] == "For week 3"
    assert answered.json()["reference"]["fields"]["title"] == "Another title"


async def test_only_ones_own_reference_can_be_corrected(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, student: uuid.UUID
) -> None:
    item = (await _add(api)).json()
    await signed_in(api, identity, OTHER)
    refused = await api.put(
        f"/v1/library/items/{item['id']}/reference", json=FIELDS, headers=bearer(OTHER)
    )

    assert refused.status_code == 404
