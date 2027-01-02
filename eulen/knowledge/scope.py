"""Explicit per-turn scope control — visible object identifiers, never a retrieval tier
(§10.6, §26.3).

A student can narrow a single turn to a specific source through an @-mention or an
attach-scoped picker. Two constraints bind the API shape, both stated as decisions:

1. **It never exposes the silo mechanism.** The parameter accepts a Library item id, an
   attachment id, a Writer document's id, a catalogue course's id, or the token
   `course_context` — things the student can see and name —
   and never a retrieval tier. §26.3 makes that a cross-cutting rule rather than a
   preference: no endpoint discloses internal mechanics, and a `kind` of `book_library`
   or `global_silo` would be exactly that, arriving through a request body instead of a
   response.
2. **It does not replace automatic scoping**, which stays the default for any unscoped
   turn. An absent `scope` is automatic, and that is the whole of the difference.

**The refusal is by construction rather than by validation, and the distinction matters.**
`ScopeKind` below holds five visible kinds and nothing else, so a request naming a retrieval tier
does not reach a check that rejects it — it fails to parse. That is what
`tests/eulen/knowledge/test_scope.py` asserts against the enum rather than against a
handler, because a validation branch is something a later phase can widen by accident and
an enum of visible kinds is not.

**`course_context` carries no ids, a course exactly one, and the other kinds cannot be
empty.** The token means "what this student is studying", which the account already knows; a
Library item or an attachment named without an id is a narrowing that narrows to nothing, and a
turn scoped to nothing would retrieve nothing while looking like it had been scoped.

**A file the student named is all the turn answers from** (`Scope.names_files`): a Library item or
an attachment. It is searched whatever the classification said, nothing else is, and no relevance
floor is held over it: the floor decides when to look elsewhere, and there is nowhere else to
look. A Writer document is not such a file: it is the student's own writing, whose text the turn
already carries, and what supports it is looked for elsewhere.

**A course is context, not a list of sources.** It says what the conversation is about: the
student's own files filed under it are what their own rung reads, the books are ranked for its
university, the course's names sharpen the search, and the model is told which course it is.
Everything else a turn may draw on stays available (`Scope.names_sources`).

**A scope the student cannot use is refused at submission, from here** (`unavailable_scope_ids`).
The conductor asks before a turn is queued; the Library rungs (`library.resolve_scope`) resolve
an item to its document through the same lookup, `_standing_for`, so the two cannot disagree
about what an item stands for. An attachment is usable when it is the student's own upload,
which is the tenant the owned rung retrieves it under.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ARRAY, Select, Uuid, column, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import Course
from eulen.knowledge.models import CorpusDocument

COURSE_CONTEXT: str = "course_context"
"""The one non-identifier token §10.6 admits.

Not an id, because what it names is not an object: it is the student's own declared
university and major (§5.4), which the account holds and the client never has to send. It
is spelled out here so the wire value has one definition rather than a literal at each
site that compares against it.
"""


class ScopeKind(StrEnum):
    """§10.6's visible kinds, and deliberately no others.

    **A closed set of visible kinds is the enforcement.** The wire shape §10.6 fixes is
    `scope: {kind, ids}` accepting *visible object identifiers only*, and the failure this
    guards is not a malicious client — it is a future phase adding `kind: "book_library"`
    because it would be convenient for a debugging surface, and thereby publishing the
    silo mechanism §10.5 keeps internal and §32.39 makes an implementation detail.
    """

    LIBRARY_ITEM = "library_item"
    """A saved Library item (§16.1). The rung that reads it shipped with Phase 11; the
    scope value is accepted from here because the wire shape is §10.6's, not a phase's."""

    ATTACHMENT = "attachment"
    """A file the student uploaded (§7.6)."""

    COURSE_CONTEXT = "course_context"
    """The declared course context — university and major, as far as onboarding got."""

    COURSE = "course"
    """One catalogue course (`accounts.models.Course`), picked in the composer or set by the
    conversation it belongs to — any course, not only the student's own programme's."""

    DOCUMENT = "document"
    """A Writer document of the student's own (§16.2). It is not in the corpus: the turn carries
    its text (`chat.workspace_reads`), so no rung searches for it."""


class EmptyScopeError(ValueError):
    """A scope named a kind that addresses objects, and named no objects.

    A turn scoped to an empty set retrieves nothing while reading, to every layer beneath
    it, as a turn that was deliberately narrowed — so it produces an ungrounded answer for
    a reason nobody can see. Refusing at construction turns that into a request the client
    can fix.
    """

    def __init__(self, kind: ScopeKind) -> None:
        self.kind = kind
        super().__init__(
            f"A scope of kind {kind.value!r} addresses objects and named none. Send at "
            "least one id, or omit `scope` entirely for automatic scoping."
        )


class OneCourseError(ValueError):
    """A course scope named no course, or more than one. A turn is about one course."""

    def __init__(self) -> None:
        super().__init__("A scope of kind 'course' names exactly one course.")


class UnscopedIdsError(ValueError):
    """`course_context` was sent with ids.

    The token names the student's own declared context rather than an object, so ids
    alongside it are a client that has misunderstood the parameter — and silently ignoring
    them would leave a student believing they had narrowed a turn to something.
    """

    def __init__(self) -> None:
        super().__init__(
            f"A scope of kind {COURSE_CONTEXT!r} names the student's own course context "
            "and takes no ids."
        )


@dataclass(frozen=True, slots=True)
class Scope:
    """One turn's explicit narrowing (§10.6).

    Constructed through `of` rather than directly wherever the values came from a client,
    so the two refusals above happen once, at the boundary, instead of at each rung that
    would otherwise have to decide what an empty id list means.
    """

    kind: ScopeKind
    ids: tuple[uuid.UUID, ...] = ()

    @property
    def is_course_context(self) -> bool:
        return self.kind is ScopeKind.COURSE_CONTEXT

    @property
    def course_id(self) -> uuid.UUID | None:
        """The course a `course` scope names, or `None` for every other kind."""
        return self.ids[0] if self.kind is ScopeKind.COURSE else None

    @property
    def names_sources(self) -> bool:
        """Whether the student named what the turn answers from, which leaves out what earlier
        answers cited and earlier conversations (`chat.turn`). A course does not: it is what the
        conversation is about, and those are part of it."""
        return self.kind is not ScopeKind.COURSE

    @property
    def names_files(self) -> bool:
        """Whether the student named the files the turn answers from, and so all of it (§10.6)."""
        return self.kind in (ScopeKind.LIBRARY_ITEM, ScopeKind.ATTACHMENT)


def of(kind: str | None, ids: Sequence[uuid.UUID] | None) -> Scope | None:
    """Build a scope from what a request carried, or `None` for automatic (§10.6).

    `None` in means `None` out, which is the default and the common case: "it does not
    replace automatic scoping" is a decision, so an unscoped turn is not a scoped turn
    with a wildcard.
    """
    if kind is None:
        return None
    resolved = ScopeKind(kind)
    identifiers = tuple(ids or ())
    if resolved is ScopeKind.COURSE_CONTEXT:
        if identifiers:
            raise UnscopedIdsError
        return Scope(kind=resolved)
    if resolved is ScopeKind.COURSE and len(identifiers) != 1:
        raise OneCourseError
    if not identifiers:
        raise EmptyScopeError(resolved)
    return Scope(kind=resolved, ids=identifiers)


_LIBRARY_ITEMS = table(
    "library_items",
    column("id"),
    column("user_id"),
    column("course_ids", ARRAY(Uuid)),
    column("deleted_at"),
    column("bookmarked_document_id"),
)
"""`library_items`, referenced **by name rather than by import**, as `lifecycle.py` references
`message_citations`: `workspace` depends on `knowledge`, and the retrieval path must not invert
that. Only the columns that resolve a scope identifier to a document, and to its courses."""


def saved_documents(user_id: object | None) -> Select[tuple[uuid.UUID]]:
    """The stored documents this student has saved in their own Library and not removed. None for
    `None`, which is a group or nobody."""
    return select(_LIBRARY_ITEMS.c.bookmarked_document_id).where(
        _LIBRARY_ITEMS.c.user_id == user_id,
        _LIBRARY_ITEMS.c.deleted_at.is_(None),
        _LIBRARY_ITEMS.c.bookmarked_document_id.is_not(None),
    )


_ATTACHMENTS = table("attachments", column("id"), column("owner_user_id"), column("kit_key_id"))
"""`attachments`, referenced by name for the same reason: `chat` depends on `knowledge`. Only the
columns that say whose an attachment is."""

_DOCUMENTS = table("documents", column("id"), column("user_id"), column("deleted_at"))
"""Writer's `documents`, referenced by name for the same reason as `library_items`."""


async def _standing_for(
    session: AsyncSession, identifiers: tuple[uuid.UUID, ...], user_id: uuid.UUID
) -> dict[uuid.UUID, uuid.UUID]:
    """Each Library identifier, and the document it stands for (`resolve_scope`). An item the
    student removed stands for nothing but its own id."""
    found = await session.execute(
        select(_LIBRARY_ITEMS.c.id, _LIBRARY_ITEMS.c.bookmarked_document_id).where(
            _LIBRARY_ITEMS.c.id.in_(identifiers),
            _LIBRARY_ITEMS.c.user_id == user_id,
            _LIBRARY_ITEMS.c.deleted_at.is_(None),
        )
    )
    standing = {row.id: row.bookmarked_document_id or row.id for row in found}
    return {identifier: standing.get(identifier, identifier) for identifier in identifiers}


async def course_filed_under(
    session: AsyncSession, scope: Scope | None, *, user_id: uuid.UUID
) -> uuid.UUID | None:
    """The one course every Library item in `scope` is filed under, or `None`.

    What a conversation opened from an item is about (`chat.conductor`). `None` where they share no
    course, or share several (§32.135): then the scope does not say which course is meant.
    """
    if scope is None or scope.kind is not ScopeKind.LIBRARY_ITEM:
        return None
    found = await session.execute(
        select(_LIBRARY_ITEMS.c.id, _LIBRARY_ITEMS.c.course_ids).where(
            _LIBRARY_ITEMS.c.id.in_(scope.ids), _LIBRARY_ITEMS.c.user_id == user_id
        )
    )
    filed = {row.id: set(row.course_ids) for row in found}
    shared = set.intersection(*(filed.get(identifier, set()) for identifier in scope.ids))
    return shared.pop() if len(shared) == 1 else None


async def unavailable_scope_ids(
    session: AsyncSession, scope: Scope | None, *, user_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """The identifiers in a `scope` that this student cannot use, in the order given.

    Checked when a turn is submitted, so a scope that could only ever step aside as
    `scope_excluded` is refused while the student can still act on it. **One answer for every
    reason**: an item that does not exist, that is another student's, that was removed, or whose
    document is not cleared for use (§10.3.1) is the same entry here. Telling them apart would
    let a student probe which identifiers belong to someone else. It is the predicate retrieval
    applies (`ranking.eligible`): cleared, not removed, and ownerless or the student's own.

    **An attachment is the student's own upload, wherever it was attached.** That is what the
    owned rung can retrieve it as (its document is the attachment's id, under the student's
    tenant), so anything else could only answer from nothing. Not narrowed to the thread's own
    files: the reader opens a new conversation scoped to the file it shows, and in a shared
    thread another member's file is never this student's to retrieve. A file only an Eulen Kit key
    brought is that key's and not the app's (§16.7). A file still being read
    is accepted: until it has been, retrieval finds nothing in it, as for a file with no text.
    """
    if scope is None:
        return ()
    if scope.kind is ScopeKind.COURSE:
        known = await session.scalar(select(Course.id).where(Course.id == scope.ids[0]))
        return () if known is not None else scope.ids
    if scope.kind is ScopeKind.ATTACHMENT:
        own = set(
            await session.scalars(
                select(_ATTACHMENTS.c.id).where(
                    _ATTACHMENTS.c.id.in_(scope.ids),
                    _ATTACHMENTS.c.owner_user_id == user_id,
                    _ATTACHMENTS.c.kit_key_id.is_(None),
                )
            )
        )
        return tuple(identifier for identifier in scope.ids if identifier not in own)
    if scope.kind is ScopeKind.DOCUMENT:
        written = set(
            await session.scalars(
                select(_DOCUMENTS.c.id).where(
                    _DOCUMENTS.c.id.in_(scope.ids),
                    _DOCUMENTS.c.user_id == user_id,
                    _DOCUMENTS.c.deleted_at.is_(None),
                )
            )
        )
        return tuple(identifier for identifier in scope.ids if identifier not in written)
    if scope.kind is not ScopeKind.LIBRARY_ITEM:
        return ()
    standing_for = await _standing_for(session, scope.ids, user_id)
    readable = set(
        await session.scalars(
            select(CorpusDocument.id).where(
                CorpusDocument.id.in_(tuple(set(standing_for.values()))),
                CorpusDocument.licence_cleared_at.is_not(None),
                CorpusDocument.deleted_at.is_(None),
                or_(
                    CorpusDocument.owner_user_id.is_(None),
                    CorpusDocument.owner_user_id == user_id,
                ),
            )
        )
    )
    return tuple(
        identifier for identifier, document in standing_for.items() if document not in readable
    )


__all__ = [
    "COURSE_CONTEXT",
    "EmptyScopeError",
    "OneCourseError",
    "Scope",
    "ScopeKind",
    "UnscopedIdsError",
    "course_filed_under",
    "of",
    "unavailable_scope_ids",
]
