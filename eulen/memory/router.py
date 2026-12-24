"""§26.2's Memory routes — the panel, as direct relational CRUD (§11.4, §4.6).

**No framework mediates this** (§11.4, `EULEN_MEMORY_ARCHITECTURE.md` §2.2). Read is a
`SELECT` scoped to the student, edit is an `UPDATE`, delete is a `DELETE`. That is the
whole design, and it is the reason the memory layer was built rather than adopted: all
three evaluated frameworks turned out to lack per-fact addressing, which is exactly what
an editable panel needs.

**A student's delete is a real delete** (§4.6). Not a soft flag, not a status change — the
row is gone. The `superseded` status exists for a *system*-initiated staleness resolution
(§11.3), which is a different operation with a different actor and is never reachable from
this router.

**The panel is first-person and visible by design** (`EULEN_UX_BLUEPRINT.md` §6.6). What
these routes return is the same text the model is shown, so a student reading their panel
is reading what Eulen actually knows rather than a rendering of it.

**The panel lists every fact Eulen still holds, including those set aside** (§11.7). A fact
that depends on a university or major the student has left is not shown to the model, but it
is stored, so it is listed — marked `applies_now: false` and naming what it depends on — and
can be corrected, re-tied or deleted like any other. A panel that hid it would make "what
Eulen remembers" untrue in exactly the case where a student is most likely to ask.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import content_language, errors
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.accounts.models import Language, Major, University, User
from eulen.accounts.reference import Entity, display_language, display_name
from eulen.memory import service
from eulen.memory.models import (
    MAX_FACT_LENGTH,
    MemoryAnchor,
    MemoryCategory,
    MemoryStatus,
    StudentContext,
)
from eulen.memory.runtime import memory_runtime

router = APIRouter(prefix="/v1", tags=["memory"])


class MemoryResponse(BaseModel):
    """One remembered fact, as the panel renders it (§11.4, §11.7).

    **The panel lists every fact Eulen still holds, and says which of them it is using.**
    `applies_now` is false for a fact that depends on a university or major the student is
    no longer in: it is kept, it is theirs to correct or delete, and it applies again if they
    return — but it is not shown to the model while they are elsewhere. `depends_on` says
    what it depends on and `university` and `major` name those, in the student's language, so
    a client can group such facts and say "from when you were at …" without a second call.
    All three describe the fact; none is a setting the client may write except through
    `MemoryCreate` and `MemoryPatch`'s `depends_on`.

    `applies_to_every_answer` says whether the fact is standing — how the student wants every
    answer shaped — which every turn includes rather than ranks (§11.5). Eulen sets it on what
    it learns; the student sets it on create and patch.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    content: str
    category: str
    created_at: datetime
    updated_at: datetime
    depends_on: MemoryAnchor
    university: str | None
    major: str | None
    applies_now: bool
    applies_to_every_answer: bool


class MemoryCreate(BaseModel):
    """`POST /v1/memories` — a fact the student wrote themselves (§26.2).

    Category is deliberately not accepted. §8.5 makes `category` the precedence field, and
    a client that could set it could file a fact as `safety_sensitive`, which is the one
    value with a precedence implication. A student's own entry is a `preference` — what
    they are telling Eulen is what they want it to know.

    `depends_on` is what the student says the fact depends on (§11.7): Eulen decides this for
    facts it learns from a conversation, and the student decides it for facts they write.
    Stated, it is final; naming a university or major the profile does not yet hold is
    refused rather than filed under nothing. Left out, the fact is tied to the present
    university or major its words name, and to nothing otherwise (B6 D11).

    `applies_to_every_answer` marks a fact about how every answer should be shaped ("always
    answer in Arabic"), which every turn then includes (§11.5); false unless they say so.
    """

    model_config = ConfigDict(extra="forbid")

    content: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FACT_LENGTH)
    ]
    depends_on: MemoryAnchor | None = None
    applies_to_every_answer: bool = False


class MemoryPatch(BaseModel):
    """`PATCH /v1/memories/{id}` — editing a fact's text, what it depends on, whether it
    applies to every answer, or any of them.

    `depends_on` re-files the fact under the student's present university and major (or
    under neither): a fact that no longer applies because they moved, but is still true of
    them, is brought back with `general` or re-tied to where they are now. At least one field
    is required, because an edit that changes nothing is a request that misunderstood the
    route.
    """

    model_config = ConfigDict(extra="forbid")

    content: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_FACT_LENGTH)
        ]
        | None
    ) = None
    depends_on: MemoryAnchor | None = None
    applies_to_every_answer: bool | None = None

    @model_validator(mode="after")
    def _names_something_to_change(self) -> MemoryPatch:
        if (
            self.content is None
            and self.depends_on is None
            and self.applies_to_every_answer is None
        ):
            raise ValueError(
                "A memory edit changes its text, what it depends on, or whether it applies to "
                "every answer."
            )
        return self


class MemoryPage(BaseModel):
    """`GET /v1/memories` — the panel's whole read (§11.4).

    `limit` is how many facts the student may hold (`service.PER_USER_CEILING`, §11.5): the
    same on every plan and counted over every fact listed, applied or set aside. It is in the
    read so a panel can say the store is full before the student writes a fact the route
    would refuse (`409 memory_full`), rather than only after.
    """

    model_config = ConfigDict(frozen=True)

    memories: tuple[MemoryResponse, ...] = Field(default_factory=tuple)
    limit: int = service.PER_USER_CEILING


async def _names(
    session: AsyncSession, entity: type[Entity], ids: set[uuid.UUID], arabic: bool
) -> dict[uuid.UUID, tuple[str, Language]]:
    """The reference entities' names in the reader's language where they have one, keyed by id,
    each with the language it is in (`display_language`)."""
    if not ids:
        return {}
    found = await session.execute(select(entity).where(entity.id.in_(ids)))
    return {
        row.id: (display_name(row, arabic), display_language(row, arabic))
        for row in found.scalars().all()
    }


async def _render(
    session: AsyncSession, entries: Sequence[service.Held], *, arabic: bool
) -> tuple[tuple[MemoryResponse, ...], frozenset[Language]]:
    """Facts as the panel renders them, with what each depends on named once for all of them,
    and the languages those names are in.

    The one place a `MemoryResponse` is built, so a fact reads the same from `GET`, `POST`
    and `PATCH`: what it depends on, and whether the student's present context applies it.
    The names are the only text here resolved into a language — a fact's words are the
    student's or Eulen's as written — so the languages returned are the names' alone
    (`Content-Language`, `content_language`), and none when no fact names anything.
    """
    universities = await _names(
        session,
        University,
        {e.memory.university_id for e in entries if e.memory.university_id is not None},
        arabic,
    )
    majors = await _names(
        session,
        Major,
        {e.memory.major_id for e in entries if e.memory.major_id is not None},
        arabic,
    )
    # Every name read was read for a fact in `entries`, so these are the names the body holds.
    languages = frozenset(language for _, language in [*universities.values(), *majors.values()])
    return tuple(
        MemoryResponse(
            id=entry.memory.id,
            content=entry.memory.content,
            category=entry.memory.category.value,
            created_at=entry.memory.created_at,
            updated_at=entry.memory.updated_at,
            depends_on=MemoryAnchor.of(entry.memory.university_id, entry.memory.major_id),
            university=_name(universities, entry.memory.university_id),
            major=_name(majors, entry.memory.major_id),
            applies_now=entry.applies_now,
            applies_to_every_answer=entry.memory.standing,
        )
        for entry in entries
    ), languages


def _name(names: dict[uuid.UUID, tuple[str, Language]], key: uuid.UUID | None) -> str | None:
    """The name `names` holds for `key`; `None` when the fact names nothing or the row is gone."""
    if key is None or key not in names:
        return None
    return names[key][0]


def _unmet(anchor: MemoryAnchor, context: StudentContext) -> errors.ApiError | None:
    """A refusal where the student asked for a dependency their profile cannot supply.

    A fact tied to a university the profile does not name would be tied to nothing while
    claiming to be tied to something, and would apply everywhere. The route says so instead:
    the same 422 every request that is well-formed and does not cohere gets
    (`errors.invalid_scope`), with the reason where a client reads facts rather than prose.
    """
    missing = service.unmet(anchor, context)
    if not missing:
        return None
    return errors.invalid_scope(
        "This fact depends on the student's " + " and ".join(missing) + ", which the profile "
        "does not name yet."
    )


@router.get("/memories", summary="What Eulen remembers")
async def list_memories(
    request: Request, response: Response, principal: PrincipalDep
) -> MemoryPage:
    """The panel's whole read (§11.4).

    Every active fact, each marked with whether it applies to the student now (§11.7). A
    superseded row is retained for the audit trail — "why does it think I'm still in my old
    major" (§11.3) — and is not something Eulen still believes, so showing it in a panel
    titled "what I remember" would be showing the wrong thing. A fact set aside because the
    student moved is different: Eulen still holds it, so it is listed.
    """
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        entries = await service.held(session, principal.user_id)
        memories, languages = await _render(session, entries, arabic=arabic)
        session.expunge_all()
    content_language.mark(response.headers, languages)
    return MemoryPage(memories=memories)


@router.post("/memories", summary="Tell Eulen something", status_code=status.HTTP_201_CREATED)
async def create_memory(
    request: Request, response: Response, principal: PrincipalDep, body: MemoryCreate
) -> MemoryResponse:
    """A fact the student wrote themselves.

    Filed as a `preference`, and the category is not a field the client may set (§8.5):
    `safety_sensitive` is the one value with a precedence implication, and a client that
    could choose it could file its own facts under it. `source_turn_id` is null, which is
    §11.2's provenance saying truthfully that no turn produced this — the student did.

    What it depends on is theirs to say (§11.7). A stated `depends_on` is final: it ties the
    fact to the university or major their profile holds now, or to nothing. Unstated, the fact
    is tied to whichever of the two its words name (`service.bound`), so a fact about where they
    study retires with the context when they move, as the judge's facts do.

    **At `PER_USER_CEILING` it is refused, `409 memory_full`** (§11.5, §32.77). The student
    asked for this fact; making room would mean quietly superseding another, which leaves the
    panel — so a fact they may have wanted would be gone to satisfy a request they did not
    know had a price. They can delete any fact, applied or set aside, and ask again.
    """
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        student = await session.get(User, principal.user_id)
        if student is None:  # pragma: no cover — the principal is an account
            raise errors.not_found()
        context = service.context_of(student)
        if body.depends_on is not None:
            refusal = _unmet(body.depends_on, context)
            if refusal is not None:
                raise refusal
            anchored_to = service.tie(body.depends_on, context)
        else:
            anchored_to = await service.binding(
                session, StudentContext(university_id=None, major_id=None), body.content, context
            )
        try:
            memory = await service.add(
                session,
                principal.user_id,
                content=body.content,
                category=MemoryCategory.PREFERENCE,
                source_turn_id=None,
                anchored_to=anchored_to,
                standing=body.applies_to_every_answer,
            )
        except service.MemoryFullError as full:
            # Refused, never paid for by giving up another fact (§32.77): the student asked
            # for this one, and the panel shows them everything they could delete instead.
            raise errors.memory_full(limit=full.limit, stored=full.stored) from full
        # Rendered inside the session: `updated_at` is the database's own default, so it is
        # expired after a flush and reading it on a detached row would raise rather than
        # return the value the database just wrote.
        [rendered], languages = await _render(
            session,
            [service.Held(memory=memory, applies_now=service.holds(memory, context))],
            arabic=arabic,
        )
    content_language.mark(response.headers, languages)
    # Queued after the write committed, so the job always finds the row (§11.4, §18.9).
    # **§6.2: an unverified account may write a fact but may not spend a credit on its
    # vector.** The row still ranks on its keyword and recency arms (§11.6), exactly as
    # `library_router`'s pin does for an account that may not consume credits.
    if principal.entitlements.may_consume_credits:
        await memory_runtime(request).dispatch_embedding(rendered.id)
    return rendered


@router.patch("/memories/{memory_id}", summary="Correct something Eulen remembers")
async def edit_memory(
    request: Request,
    response: Response,
    principal: PrincipalDep,
    memory_id: uuid.UUID,
    patch: MemoryPatch,
) -> MemoryResponse:
    """Change a fact's text, what it depends on, or both (§11.4, §11.7).

    A new text clears the embedding and recomputes it asynchronously; the row stays readable
    and rankable on its other arms in the interim (§11.4, §11.5). Changing only what it
    depends on leaves the embedding, because the words are the same — and is how a fact set
    aside by a move is brought back (`general`) or re-tied to where the student is now. A new
    text with no `depends_on` keeps what the fact depended on, and is tied as well to the
    present university or major it names (`service.bound`); a stated `depends_on` is final.

    A fact Eulen has retired (§11.3) is not found, as a deleted one is: it is on no panel and
    in no answer, so an edit to it would change nothing the student could see.
    """
    arabic = principal.user.preferred_language is Language.AR
    async with runtime_of(request).database.session() as session:
        # Read and locked in the session that changes it (`service.locked`): a copy read
        # earlier and merged back would write its every field over a change made since.
        memory = await service.locked(session, principal.user_id, memory_id)
        if memory is None or memory.status is not MemoryStatus.ACTIVE:
            raise errors.not_found()
        student = await session.get(User, principal.user_id)
        if student is None:  # pragma: no cover — the principal is an account
            raise errors.not_found()
        context = service.context_of(student)
        anchored_to: StudentContext | None = None
        if patch.depends_on is not None:
            refusal = _unmet(patch.depends_on, context)
            if refusal is not None:
                raise refusal
            anchored_to = service.tie(patch.depends_on, context)
        elif patch.content is not None:
            anchored_to = await service.binding(
                session,
                StudentContext(university_id=memory.university_id, major_id=memory.major_id),
                patch.content,
                context,
            )
        await service.edit(
            session,
            memory,
            content=patch.content,
            anchored_to=anchored_to,
            standing=patch.applies_to_every_answer,
        )
        await session.refresh(memory)
        [rendered], languages = await _render(
            session,
            [service.Held(memory=memory, applies_now=service.holds(memory, context))],
            arabic=arabic,
        )
    content_language.mark(response.headers, languages)
    if patch.content is not None and principal.entitlements.may_consume_credits:
        await memory_runtime(request).dispatch_embedding(memory_id)
    return rendered


@router.delete(
    "/memories/{memory_id}",
    summary="Make Eulen forget something",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_memory(
    request: Request, principal: PrincipalDep, memory_id: uuid.UUID
) -> Response:
    """§4.6's hard delete — a student pressing that button gets a real delete.

    Never a soft flag. §4.6 lists three deletion semantics precisely so this one is not
    quietly converted into another, and `EULEN_MEMORY_ARCHITECTURE.md` §2.2 states it in
    the same words: "a real `DELETE FROM user_memories WHERE id = ?` — never a soft flag,
    when it's the student pressing the button."
    """
    async with runtime_of(request).database.session() as session:
        memory = await service.locked(session, principal.user_id, memory_id)
        if memory is None:
            raise errors.not_found()
        await service.delete(session, memory)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
