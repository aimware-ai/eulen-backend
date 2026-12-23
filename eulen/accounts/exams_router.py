"""A person's exam dates over the API (§26.2, §32.130): save, change, remove, and take them to a
phone's calendar. On every plan: no route here reads a tier or spends anything."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from typing import Annotated, Final

from fastapi import APIRouter, Request, Response, status
from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints

from eulen.accounts import errors, exams
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.models import Language
from eulen.accounts.router import is_known_timezone

router = APIRouter(prefix="/v1", tags=["exams"])

MAX_TITLE: Final = 120
MAX_COVERS: Final = 300
"""Room for a chapter list. Every exam ahead is told to chat, so it stays short."""


def _one_line(title: str) -> str:
    """A title is one line wherever it is shown, and wherever a model reads it."""
    return " ".join(title.split())


def _said(covers: str) -> str | None:
    """Left blank is not said."""
    return _one_line(covers) or None


def _wall_clock(at_time: time) -> time:
    """To the minute, in the exam's own zone: `timezone` says which."""
    if at_time.tzinfo is not None:
        raise ValueError("`at_time` is a wall-clock time; `timezone` names its zone.")
    return at_time.replace(second=0, microsecond=0)


class ExamCourse(BaseModel):
    """The course an exam is of."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    code: str | None
    name_en: str
    name_ar: str


class ExamResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    title: str
    course: ExamCourse | None
    on_date: date
    at_time: time | None
    """The wall-clock time it starts, or null where the person gave none."""

    timezone: str
    """The IANA zone `on_date` and `at_time` are in."""

    covers: str | None
    """What it covers, in the person's own words, or null where they did not say."""

    days_left: int
    """Calendar days from today to the exam, in its own zone: `0` on its day, negative after."""


class ExamRequest(BaseModel):
    """The whole of an exam, for saving one and for saving over one."""

    model_config = ConfigDict(extra="forbid")

    title: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TITLE),
        AfterValidator(_one_line),
    ]
    course_id: uuid.UUID | None = None
    on_date: date
    at_time: Annotated[time, AfterValidator(_wall_clock)] | None = None
    timezone: Annotated[str, StringConstraints(max_length=64)]
    covers: (
        Annotated[str, StringConstraints(max_length=MAX_COVERS), AfterValidator(_said)] | None
    ) = None

    def fields(self) -> exams.ExamFields:
        if not is_known_timezone(self.timezone):
            raise errors.invalid_scope(f"{self.timezone!r} is not a known IANA timezone.")
        return exams.ExamFields(
            title=self.title,
            course_id=self.course_id,
            on_date=self.on_date,
            at_time=self.at_time,
            timezone=self.timezone,
            covers=self.covers,
        )


def response_of(entry: exams.SavedExam, now: datetime) -> ExamResponse:
    exam, course = entry.exam, entry.course
    return ExamResponse(
        id=exam.id,
        title=exam.title,
        course=(
            ExamCourse(
                id=course.id,
                code=course.code,
                name_en=course.name(arabic=False),
                name_ar=course.name(arabic=True),
            )
            if course is not None
            else None
        ),
        on_date=exam.on_date,
        at_time=exam.at_time,
        timezone=exam.timezone,
        covers=exam.covers,
        days_left=exams.days_left(exam, now),
    )


@router.get("/exams", summary="The person's exam dates")
async def list_exams(
    request: Request, principal: PrincipalDep, course_id: uuid.UUID | None = None
) -> list[ExamResponse]:
    """Every exam saved, soonest first and past ones included; with `course_id`, that course's."""
    now = datetime.now(UTC)
    async with runtime_of(request).database.session() as session:
        held = await exams.saved(session, principal.user_id, course_id=course_id)
        return [response_of(entry, now) for entry in held]


@router.post("/exams", status_code=status.HTTP_201_CREATED, summary="Save an exam date")
async def create_exam(request: Request, principal: PrincipalDep, body: ExamRequest) -> ExamResponse:
    """Save an exam, on any plan. Sending the same exam again returns the one already saved."""
    now = datetime.now(UTC)
    async with runtime_of(request).database.session() as session:
        entry = await exams.create(session, principal.user, body.fields(), now=now)
        return response_of(entry, now)


@router.get(
    "/exams/calendar.ics",
    summary="The person's exams as a calendar file",
    response_class=Response,
    responses={200: {"content": {"text/calendar": {}}}},
)
async def export_exams(
    request: Request, principal: PrincipalDep, exam_id: uuid.UUID | None = None
) -> Response:
    """One exam, or every one still ahead, as an iCalendar file. Nothing to put in it is a
    `404`: a calendar refuses an empty file."""
    async with runtime_of(request).database.session() as session:
        if exam_id is not None:
            entries: tuple[exams.SavedExam, ...] = (
                await exams.get(session, principal.user_id, exam_id),
            )
        else:
            entries = await exams.ahead(session, principal.user_id, now=datetime.now(UTC))
        if not entries:
            raise errors.not_found()
        content = exams.to_ical(entries, arabic=principal.user.preferred_language is Language.AR)
    return Response(
        content=content,
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="eulen-exams.ics"',
            "Cache-Control": "no-store",
        },
    )


@router.put("/exams/{exam_id}", summary="Change an exam date")
async def replace_exam(
    request: Request, principal: PrincipalDep, exam_id: uuid.UUID, body: ExamRequest
) -> ExamResponse:
    """Save over one exam: what the body leaves out is cleared."""
    now = datetime.now(UTC)
    async with runtime_of(request).database.session() as session:
        entry = await exams.replace(session, principal.user, exam_id, body.fields(), now=now)
        return response_of(entry, now)


@router.delete(
    "/exams/{exam_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Remove an exam date"
)
async def delete_exam(request: Request, principal: PrincipalDep, exam_id: uuid.UUID) -> None:
    async with runtime_of(request).database.session() as session:
        await exams.delete(session, principal.user_id, exam_id)
