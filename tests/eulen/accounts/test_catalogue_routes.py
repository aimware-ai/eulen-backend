"""The pickers' lists and the course pages over the API (§5.4, §5.5, §32.127, §32.128)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts.models import Course, Role, User
from tests.conftest import StubIdentityProvider, bearer
from tests.eulen.accounts.test_catalogue import _file, _parsed
from tests.eulen.agent.conftest import signed_in_fresh

TOKEN = "catalogue-reader"


@pytest.fixture
async def reader(
    api: httpx2.AsyncClient, identity: StubIdentityProvider, session: AsyncSession
) -> uuid.UUID:
    """An account, beside the made-up catalogue `test_catalogue` imports."""
    user_id = await signed_in_fresh(api, identity, TOKEN)
    await catalogue.apply(session, _parsed(_file()), now=datetime(2026, 12, 21, tzinfo=UTC))
    await session.commit()
    return user_id


async def _get(api: httpx2.AsyncClient, path: str, **params: str) -> httpx2.Response:
    return await api.get(f"/v1/{path}", params=params, headers=bearer(TOKEN))


async def test_the_countries_are_the_ones_eulen_is_offered_in(
    api: httpx2.AsyncClient, reader: uuid.UUID
) -> None:
    response = await _get(api, "catalogue/countries")

    assert response.json() == [{"code": "JO", "name_en": "Jordan", "name_ar": "الأردن"}]


async def test_universities_are_one_countrys_with_what_a_picker_finds_and_shows_them_by(
    api: httpx2.AsyncClient, reader: uuid.UUID
) -> None:
    [offered] = (await _get(api, "catalogue/universities", country="JO")).json()

    assert offered["name_en"] == "Northfield University"
    assert offered["logo"] == "northfield"
    assert "nfu" in offered["aliases"]
    everywhere = (await _get(api, "catalogue/universities")).json()
    assert {each["name_en"] for each in everywhere} == {
        "Northfield University",
        "Southvale University",
    }
    assert (await _get(api, "catalogue/universities", country="jordan")).status_code == 422


async def test_a_course_page_carries_what_its_university_publishes(
    api: httpx2.AsyncClient, reader: uuid.UUID, session: AsyncSession
) -> None:
    ids = dict(
        (await session.execute(select(Course.code, Course.id).where(Course.code.is_not(None))))
        .tuples()
        .all()
    )

    detail = (await _get(api, f"courses/{ids['PHY 101']}")).json()

    assert detail["credit_hours"] == 3
    assert detail["outline"]["topics"] == ["Motion", "Energy"]
    # One it builds on is in the catalogue and opens; the other is known by its code alone.
    assert detail["prerequisites"] == [
        {
            "id": str(ids["MTH 101"]),
            "code": "MTH 101",
            "name_en": "Calculus I",
            "name_ar": "تفاضل وتكامل 1",
        },
        {"id": None, "code": "SCI 099", "name_en": None, "name_ar": None},
    ]
    plain = (await _get(api, f"courses/{ids['MTH 101']}")).json()
    assert (plain["outline"], plain["prerequisites"], plain["credit_hours"]) == (None, [], None)


async def test_courses_answer_only_someone_they_are_for(
    api: httpx2.AsyncClient, reader: uuid.UUID, session: AsyncSession
) -> None:
    """A researcher is not shown an empty student page: there is no such page (§5.5)."""
    course_id = (await session.execute(select(Course.id).limit(1))).scalar_one()
    paths = (f"courses/{course_id}", "courses/mine", "courses?q=a")

    async def answered(role: Role | None) -> set[int]:
        user = await session.get(User, reader, populate_existing=True)
        assert user is not None
        user.role = role
        await session.commit()
        return {(await api.get(f"/v1/{path}", headers=bearer(TOKEN))).status_code for path in paths}

    assert await answered(None) == {200}
    assert await answered(Role.STUDENT) == {200}
    assert await answered(Role.LECTURER) == {200}
    assert await answered(Role.RESEARCHER) == {404}
    # The pickers stay theirs: a researcher may still name a university and a field.
    assert (await _get(api, "catalogue/universities")).status_code == 200
