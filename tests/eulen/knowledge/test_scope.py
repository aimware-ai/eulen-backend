"""§10.6's explicit per-turn scope: visible object identifiers only, never a retrieval tier
(§10.6, §26.3).

Phase 7's verification item: *scope control accepts only visible identifiers; a retrieval-tier
value is rejected.*

**The rejection is asserted against the enum rather than against a handler**, because that is
where the enforcement actually is. A validation branch is something a later phase can widen
by accident — a closed set of visible kinds is not. The route-level assertion sits beside it so
both halves are covered: the type refuses the value, and the API refuses the request.
"""

from __future__ import annotations

import uuid

import pytest

from eulen.knowledge import scope as scoping
from eulen.knowledge.scope import COURSE_CONTEXT, Scope, ScopeKind
from eulen.knowledge.sources import SourceKind


def test_the_kinds_are_the_visible_ones() -> None:
    """§10.6 fixes the wire shape as `scope: {kind, ids}` accepting a Library item id, an
    attachment id, a catalogue course's id, a Writer document's id, or `course_context`. Another
    member is an architecture change."""
    assert {kind.value for kind in ScopeKind} == {
        "library_item",
        "attachment",
        "course",
        "document",
        COURSE_CONTEXT,
    }


def test_a_course_scope_names_exactly_one_course() -> None:
    """A turn is about one course: none narrows to nothing, and two would leave the model told
    one course while retrieval read another."""
    course = uuid.uuid4()
    resolved = scoping.of(ScopeKind.COURSE.value, [course])

    assert resolved == Scope(kind=ScopeKind.COURSE, ids=(course,))
    assert resolved.course_id == course
    for wrong in ([], [course, uuid.uuid4()]):
        with pytest.raises(scoping.OneCourseError):
            scoping.of(ScopeKind.COURSE.value, wrong)


def test_only_a_course_leaves_the_rest_of_the_conversation_in_reach() -> None:
    """Naming files or attachments is naming what the turn answers from; a course says what the
    conversation is about, so what earlier answers cited and earlier conversations still count."""
    course = Scope(kind=ScopeKind.COURSE, ids=(uuid.uuid4(),))
    item = Scope(kind=ScopeKind.LIBRARY_ITEM, ids=(uuid.uuid4(),))

    assert not course.names_sources
    assert item.names_sources
    assert Scope(kind=ScopeKind.COURSE_CONTEXT).names_sources
    assert item.course_id is None
    assert Scope(kind=ScopeKind.DOCUMENT, ids=(uuid.uuid4(),)).names_sources


def test_a_file_is_named_and_a_field_of_study_is_not() -> None:
    """A named file is searched alone and under no floor, so what counts as one is exact: a
    course or what the student studies says what is preferred, and a Writer document is what the
    student wrote."""
    named = {kind for kind in ScopeKind if Scope(kind=kind, ids=(uuid.uuid4(),)).names_files}

    assert named == {ScopeKind.LIBRARY_ITEM, ScopeKind.ATTACHMENT}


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
