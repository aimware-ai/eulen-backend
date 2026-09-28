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
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import select

from eulen.accounts import errors
from eulen.accounts.dependencies import PrincipalDep, runtime_of
from eulen.chat.runtime import runtime_of as chat_runtime_of
from eulen.chat.schemas import MemoryCreate, MemoryPage, MemoryPatch, MemoryResponse
from eulen.memory import service
from eulen.memory.models import MemoryCategory, UserMemory

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["memory"])


def _memory(memory: UserMemory) -> MemoryResponse:
    return MemoryResponse(
        id=memory.id,
        content=memory.content,
        category=memory.category.value,
        created_at=memory.created_at,
        updated_at=memory.updated_at,
    )


async def _embed_later(request: Request, memory_id: uuid.UUID) -> None:
    """Enqueue the fact's embedding, charged to the student who wrote it (§11.4, §18.9).

    After the write commits, so the job always finds the row. With no broker the fact simply
    stays rankable on its other two arms (§11.6) — a write is never refused over its vector.
    """
    chat = chat_runtime_of(request)
    if chat.embed is None or chat.queue is None or chat.queue_of is None:
        return
    try:
        await chat.queue.enqueue_job(
            "embed_memory", str(memory_id), panel=True, _queue_name=chat.queue_of("embed_memory")
        )
    except Exception:
        logger.warning("A fact's embedding could not be enqueued; it ranks without one")


async def _owned(request: Request, memory_id: uuid.UUID, user_id: uuid.UUID) -> UserMemory | None:
    """One fact, scoped to its owner.

    The tenant filter is in the query rather than a check after it (§32.21): a filter that
    runs is stronger than a comparison somebody has to remember to write, and this table
    holds the most personal rows in the schema.
    """
    async with runtime_of(request).database.session() as session:
        found = await session.execute(
            select(UserMemory).where(UserMemory.id == memory_id, UserMemory.user_id == user_id)
        )
        memory = found.scalars().first()
        if memory is not None:
            session.expunge(memory)
        return memory


@router.get("/memories", summary="What Eulen remembers")
async def list_memories(request: Request, principal: PrincipalDep) -> MemoryPage:
    """The panel's whole read (§11.4).

    Active facts only. A superseded row is retained for the audit trail — "why does it
    think I'm still in my old major" (§11.3) — and is not something Eulen still believes,
    so showing it in a panel titled "what I remember" would be showing the wrong thing.
    """
    async with runtime_of(request).database.session() as session:
        memories = await service.active(session, principal.user_id)
        session.expunge_all()
    return MemoryPage(memories=tuple(_memory(memory) for memory in memories))


@router.post("/memories", summary="Tell Eulen something", status_code=status.HTTP_201_CREATED)
async def create_memory(
    request: Request, principal: PrincipalDep, body: MemoryCreate
) -> MemoryResponse:
    """A fact the student wrote themselves.

    Filed as a `preference`, and the category is not a field the client may set (§8.5):
    `safety_sensitive` is the one value with a precedence implication, and a client that
    could choose it could file its own facts under it. `source_turn_id` is null, which is
    §11.2's provenance saying truthfully that no turn produced this — the student did.
    """
    async with runtime_of(request).database.session() as session:
        memory = await service.add(
            session,
            principal.user_id,
            content=body.content,
            category=MemoryCategory.PREFERENCE,
            source_turn_id=None,
        )
        # Rendered inside the session: `updated_at` carries an `onupdate`, so it is
        # expired after a flush and reading it on a detached row would raise rather than
        # return the value the database just wrote.
        rendered = _memory(memory)
    await _embed_later(request, rendered.id)
    return rendered


@router.patch("/memories/{memory_id}", summary="Correct something Eulen remembers")
async def edit_memory(
    request: Request, principal: PrincipalDep, memory_id: uuid.UUID, patch: MemoryPatch
) -> MemoryResponse:
    """Change a fact's text (§11.4).

    The embedding is cleared and recomputed asynchronously; the row stays readable and
    rankable on its other arms in the interim (§11.4, §11.5).
    """
    memory = await _owned(request, memory_id, principal.user_id)
    if memory is None:
        raise errors.not_found()
    async with runtime_of(request).database.session() as session:
        merged = await session.merge(memory)
        await service.edit(session, merged, content=patch.content)
        await session.refresh(merged)
        rendered = _memory(merged)
    await _embed_later(request, memory_id)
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
    memory = await _owned(request, memory_id, principal.user_id)
    if memory is None:
        raise errors.not_found()
    async with runtime_of(request).database.session() as session:
        merged = await session.merge(memory)
        await service.delete(session, merged)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
