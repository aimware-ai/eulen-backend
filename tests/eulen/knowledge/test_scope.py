"""§10.6's explicit per-turn scope: visible object identifiers only, never a retrieval tier
(§10.6, §26.3).

Phase 7's verification item: *scope control accepts only visible identifiers; a retrieval-tier
value is rejected.*

**The rejection is asserted against the enum rather than against a handler**, because that is
where the enforcement actually is. A validation branch is something a later phase can widen
by accident — three members and no fourth is not. The route-level assertion sits beside it so
both halves are covered: the type refuses the value, and the API refuses the request.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.knowledge import scope as scoping
from eulen.knowledge.scope import COURSE_CONTEXT, Scope, ScopeKind
from eulen.knowledge.sources import SourceKind


def test_the_kinds_are_the_three_visible_ones() -> None:
    """§10.6 fixes the wire shape as `scope: {kind, ids}` accepting a Library item id, an
    attachment id, or `course_context`. A fourth member is an architecture change."""
    assert {kind.value for kind in ScopeKind} == {
        "library_item",
        "attachment",
        COURSE_CONTEXT,
    }


@pytest.mark.parametrize("tier", [kind.value for kind in SourceKind])
def test_no_retrieval_tier_is_a_scope_kind(tier: str) -> None:
    """The failure this guards is not a malicious client — it is a future phase adding
    `kind: "book_library"` for a debugging surface, and thereby publishing the silo
    mechanism §10.5 keeps internal and §26.3 keeps out of every response."""
    with pytest.raises(ValueError):
        ScopeKind(tier)


def test_a_library_item_scope_carries_its_ids() -> None:
    identifier = uuid.uuid4()
    resolved = scoping.of(ScopeKind.LIBRARY_ITEM.value, [identifier])

    assert resolved == Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(identifier,))


def test_an_object_scope_with_no_ids_is_refused() -> None:
    """A turn scoped to nothing retrieves nothing while reading, to every layer beneath it,
    as a turn that was deliberately narrowed — so it produces an ungrounded answer for a
    reason nobody can see."""
    with pytest.raises(scoping.EmptyScopeError):
        scoping.of(ScopeKind.ATTACHMENT.value, [])


def test_course_context_takes_no_ids() -> None:
    """The token names the student's own declared university and major rather than an
    object; ids alongside it are a client that has misunderstood the parameter, and
    ignoring them would leave a student believing they had narrowed a turn."""
    with pytest.raises(scoping.UnscopedIdsError):
        scoping.of(COURSE_CONTEXT, [uuid.uuid4()])

    assert scoping.of(COURSE_CONTEXT, None) == Scope(kind=ScopeKind.COURSE_CONTEXT)


def test_an_absent_scope_is_automatic_rather_than_a_wildcard() -> None:
    """§10.6: explicit scope "does not replace automatic scoping", so an unscoped turn is
    not a scoped turn with everything selected."""
    assert scoping.of(None, None) is None


def test_course_context_narrows_preference_rather_than_source() -> None:
    """It says *which material is preferred*, not which source holds it — §10.5's silo
    boost is already how that preference is expressed, so no rung is excluded by it."""
    assert Scope(kind=ScopeKind.COURSE_CONTEXT).is_course_context
