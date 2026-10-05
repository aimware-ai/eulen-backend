"""Explicit per-turn scope control — visible object identifiers, never a retrieval tier
(§10.6, §26.3).

A student can narrow a single turn to a specific source through an @-mention or an
attach-scoped picker. Two constraints bind the API shape, both stated as decisions:

1. **It never exposes the silo mechanism.** The parameter accepts a Library item id, an
   attachment id, or the token `course_context` — things the student can see and name —
   and never a retrieval tier. §26.3 makes that a cross-cutting rule rather than a
   preference: no endpoint discloses internal mechanics, and a `kind` of `book_library`
   or `global_silo` would be exactly that, arriving through a request body instead of a
   response.
2. **It does not replace automatic scoping**, which stays the default for any unscoped
   turn. An absent `scope` is automatic, and that is the whole of the difference.

**The refusal is by construction rather than by validation, and the distinction matters.**
`ScopeKind` below holds three members and no fourth, so a request naming a retrieval tier
does not reach a check that rejects it — it fails to parse. That is what
`tests/eulen/knowledge/test_scope.py` asserts against the enum rather than against a
handler, because a validation branch is something a later phase can widen by accident and
an enum with three members is not.

**`course_context` carries no ids, and the two other kinds cannot be empty.** The token
means "what this student is studying", which the account already knows; a Library item or
an attachment named without an id is a narrowing that narrows to nothing, and a turn
scoped to nothing would retrieve nothing while looking like it had been scoped.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

COURSE_CONTEXT: str = "course_context"
"""The one non-identifier token §10.6 admits.

Not an id, because what it names is not an object: it is the student's own declared
university and major (§5.4), which the account holds and the client never has to send. It
is spelled out here so the wire value has one definition rather than a literal at each
site that compares against it.
"""


class ScopeKind(StrEnum):
    """§10.6's three visible kinds, and deliberately no others.

    **Three members is the enforcement.** The wire shape §10.6 fixes is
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
    if not identifiers:
        raise EmptyScopeError(resolved)
    return Scope(kind=resolved, ids=identifiers)


__all__ = [
    "COURSE_CONTEXT",
    "EmptyScopeError",
    "Scope",
    "ScopeKind",
    "UnscopedIdsError",
    "of",
]
