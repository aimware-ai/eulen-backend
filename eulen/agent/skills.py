"""Skills — a reusable, named instruction bundle, invoked with no privilege beyond
what the student already has (§15).

## Model Experience

**Model-visible text:** the catalog (`catalog_message`) — name plus bounded
description per skill, region-A-adjacent and stable across a user's own turns — and,
only on invocation, the invoked skill's full `body`, folded into that one turn's own
content as though the student had typed it (§15.2).

**Token effect:** the catalog costs roughly `skill_catalog_max_entries` ×
`skill_description_max_characters` / 4 tokens on every turn a student who has any
skills sends — bounded and small by construction (§15.3). A skill's body costs
whatever it costs, on the turn that invokes it and no other.

**KV cache effect:** the catalog is deterministically ordered and unchanged between a
user's turns until their skill set genuinely changes, which is what keeps it
prefix-cacheable across that user's own history even though it is not shared across
users (§15.3). The invoked body is per-turn and therefore never cached.

---

**Structurally capped privilege, not review** (§15.2, §32.50). A skill can never
invoke anything, or reach any privilege, beyond what a normal user turn already could.
This module never gives a skill body anywhere near tool selection —
`eulen/inference/tools.py::select_tools` takes only a registry, and nothing here ever
constructs an `InferenceRequest` differently because a skill is active. Running a
skill is architecturally identical to the student typing the skill's instruction
directly: this module implements that literally, folding the invoked body into the
turn's own model-facing content (`eulen/chat/turn.py::TurnRunner.prepare`) rather than
adding a privileged channel for it.

**Two-stage progressive disclosure** (§15.3): `catalog_message` returns the stable,
capped list; `resolve_invocation` returns one skill's full body, and only the latter
is ever called with a specific skill in mind.

**Adoption copies the body** (§15.4): `adopt` reads the published skill's body *once*,
at adoption time, and writes a new, independent row. A later edit by the original
author never reaches an adopter, because there is no reference left to change.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.base import AppSettings
from eulen.accounts import errors
from eulen.accounts.entitlements import SkillAccess, entitlements_for
from eulen.accounts.subscriptions import Subscription
from eulen.agent.models import (
    Skill,
    SkillProvenance,
    SkillPublication,
    SkillPublicationStatus,
    SkillStatus,
)
from eulen.inference.wire import Message

CATALOG_OPEN: str = "[skills available to invoke]"
CATALOG_CLOSE: str = "[end of available skills]"

SKILL_NAME_MAX_CHARACTERS: Final = 200
"""The bound on a name as the catalog renders it (§15.3).

A name is written by a student and shown in every turn's region A, so an unbounded one is
a catalog entry a single skill can make arbitrarily expensive. Matches the schema's own
`max_length`, and is applied here as well because a skill adopted from a listing or seeded
as a platform skill could otherwise arrive longer than the schema would have allowed."""


class SkillNotInvocableError(ValueError):
    """A skill id was given that does not exist, is dormant, or is not this
    student's to invoke (§15.2, §15.5).

    One error for all three, following §21.2's "a prober learns nothing from which
    one they got": a skill another student owns and a skill that has gone dormant on
    downgrade look identical from outside.
    """


_ACCESS_LADDER: tuple[SkillAccess, ...] = (
    SkillAccess.PLATFORM,
    SkillAccess.AGENT_CREATED,
    SkillAccess.USER_CREATED,
)
"""§10.2's skills ladder, least entitled first."""

_CREATED_AT: dict[SkillProvenance, SkillAccess] = {
    SkillProvenance.PLATFORM: SkillAccess.PLATFORM,
    SkillProvenance.AGENT_CREATED: SkillAccess.AGENT_CREATED,
    SkillProvenance.USER_CREATED: SkillAccess.USER_CREATED,
}
"""The rung of the ladder each provenance needs (§15.1): who could have made it."""


def usable_provenances(subscription: Subscription) -> tuple[SkillProvenance, ...]:
    """The provenances an account may invoke **right now** — §15.5's dormancy, computed.

    A skill is usable while its owner still holds the tier that could have created it, and
    dormant — invisible in the catalog and un-invokable — for as long as they do not. That
    is §10.8's pause-not-delete rule for everything a paid tier unlocked: nothing about the
    row changes on a downgrade, so a re-upgrade restores it exactly, and nothing about it is
    stored, because §32.58 makes dormancy a computation at the point of use rather than a
    write a job would have to make and unmake. `SkillStatus.DORMANT` is the student's own
    switch and is independent of this.

    Agent-created skills follow the same rule on a drop to Idle (founder, 2026-09-24): they
    are a Mach+ capability like the rest.
    """
    reach = _ACCESS_LADDER.index(entitlements_for(subscription).skills)
    return tuple(
        provenance
        for provenance, needed in _CREATED_AT.items()
        if _ACCESS_LADDER.index(needed) <= reach
    )


async def catalog_for(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    subscription: Subscription,
    max_entries: int,
    personal: bool = True,
) -> tuple[Skill, ...]:
    """§15.3's per-user catalog: platform skills plus this student's own, active and not
    dormant (§15.5), deterministically ordered and capped.

    Sorted by name rather than by recency, because §15.3 requires the catalog "byte-
    identical across turns until the set genuinely changes" — an order that depended
    on when a skill was created or last used would reorder itself for reasons that
    have nothing to do with the set changing.

    **`personal=False` drops this student's own skills, keeping the platform library**
    (founder, 2026-10-13). A shared thread's turn is read by the whole group, so a catalog
    naming a student's private skills would tell the group what they built — the same leakage
    the shared-thread rules already close for memory and uploads (§16.5.1). No explicit
    "share this skill with the group" path exists, so personal skills are withheld rather
    than offered under a disclosure that does not exist yet; the platform library is shared
    by construction and stays.
    """
    filters = [Skill.status == SkillStatus.ACTIVE]
    if personal:
        filters.append(
            or_(
                Skill.owner_user_id.is_(None),
                and_(
                    Skill.owner_user_id == user_id,
                    Skill.provenance.in_(usable_provenances(subscription)),
                ),
            )
        )
    else:
        filters.append(Skill.owner_user_id.is_(None))
    found = await session.execute(
        select(Skill).where(*filters).order_by(Skill.name).limit(max_entries)
    )
    return tuple(found.scalars().all())


def catalog_message(entries: tuple[Skill, ...], *, description_limit: int) -> Message | None:
    """The catalog as region A's own trailing block (§8.2, §15.3), or `None` for a
    student with no skills at all — an empty catalog costs nothing rather than framing
    around no content."""
    if not entries:
        return None
    lines = [CATALOG_OPEN]
    for skill in entries:
        name = skill.name[:SKILL_NAME_MAX_CHARACTERS]
        description = skill.description[:description_limit]
        lines.append(f"- {name}: {description}")
    lines.append(CATALOG_CLOSE)
    return Message.user("\n".join(lines))


async def resolve_invocation(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    skill_id: uuid.UUID,
    subscription: Subscription,
    shared: bool = False,
) -> str:
    """The one skill body a student explicitly invoked, or an honest refusal (§15.2).

    Invocable means: active, not dormant on this account's current tier (§15.5), and
    either platform-provided or owned by this student. A skill another student owns is
    refused identically to one that does not exist (§21.2).

    **A personal skill cannot be invoked in a shared thread** (founder, 2026-10-13): the body
    is folded into the turn as ordinary content, and in a shared thread that content is read by
    the whole group, so a student's own skill would be exercised in front of everyone without
    their having shared it. Platform skills are unaffected — they are everyone's.
    """
    skill = await session.get(Skill, skill_id)
    if (
        skill is None
        or skill.status is not SkillStatus.ACTIVE
        or (skill.owner_user_id is not None and skill.owner_user_id != user_id)
        or (
            skill.owner_user_id is not None
            and skill.provenance not in usable_provenances(subscription)
        )
        or (shared and skill.owner_user_id is not None)
    ):
        raise SkillNotInvocableError
    return skill.body


async def create(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    subscription: Subscription,
    name: str,
    description: str,
    body: str,
    settings: AppSettings,
) -> Skill:
    """A student authors a fully custom skill from scratch — Escape only (§15.1)."""
    if entitlements_for(subscription).skills is not SkillAccess.USER_CREATED:
        raise errors.not_entitled()
    skill = Skill(
        owner_user_id=user_id,
        provenance=SkillProvenance.USER_CREATED,
        name=name[:SKILL_NAME_MAX_CHARACTERS],
        description=description[: settings.skill_description_max_characters],
        body=body[: settings.skill_body_max_characters],
        status=SkillStatus.ACTIVE,
    )
    session.add(skill)
    await session.flush()
    return skill


async def update(
    session: AsyncSession,
    skill: Skill,
    *,
    name: str | None,
    description: str | None,
    body: str | None,
    status: SkillStatus | None,
    settings: AppSettings,
) -> Skill:
    """Edit a student's own skill. Never a published one's already-adopted copies —
    see this module's docstring: adoption copies the body, so an edit here changes
    nothing an adopter reads (§15.4).

    **Editing a listed skill withdraws its listing** (`_withdraw_listing`): the community
    library serves the live row, so an edit made after approval would otherwise reach every
    new adopter unreviewed. The change sends it back to `pending`, and it returns to the
    library only when a reviewer lists it again.

    **`status` is the student's own on/off switch** (§15.5): `dormant` hides the skill from
    the catalog and refuses invocation without deleting anything, exactly as a downgrade
    does — and it is independent of the tier computation `usable_provenances` performs. A
    switch that changes the status **withdraws a listing too**, for the reason an edit does:
    a listing is a reviewed artefact of a skill a student was offering, and "off" means off
    everywhere, not only in their own catalog (founder, 2026-10-13). Switching back on leaves
    the listing `pending`, so it is reviewed again before it is offered to anyone.
    """
    changed = False
    if name is not None and name != skill.name:
        skill.name = name[:SKILL_NAME_MAX_CHARACTERS]
        changed = True
    if description is not None and description != skill.description:
        skill.description = description[: settings.skill_description_max_characters]
        changed = True
    if body is not None and body != skill.body:
        skill.body = body[: settings.skill_body_max_characters]
        changed = True
    if status is not None and status is not skill.status:
        skill.status = status
        changed = True
    skill.updated_at = datetime.now(UTC)
    if changed:
        await _withdraw_listing(session, skill.id)
    await session.flush()
    return skill


async def _withdraw_listing(session: AsyncSession, skill_id: uuid.UUID) -> None:
    """Send a listed skill back to `pending` after an edit (§15.4).

    The one place a listing can be withdrawn by an edit. A pending or rejected publication
    is left as it is — it is already awaiting a decision, and the edit is simply part of what
    the reviewer will see.
    """
    found = await session.execute(
        select(SkillPublication).where(
            SkillPublication.skill_id == skill_id,
            SkillPublication.status == SkillPublicationStatus.LISTED,
        )
    )
    for publication in found.scalars().all():
        publication.status = SkillPublicationStatus.PENDING
        publication.reviewer_id = None
        publication.decision_note = None
        publication.decided_at = None


async def submit_for_review(session: AsyncSession, skill: Skill) -> SkillPublication:
    """Publish a user-created skill to the community library (§15.4).

    **A private, unpublished skill needs no review at all** — this is the one call
    that starts the review clock, and only a user-created skill may take it: a
    platform skill is already reviewed by construction and an agent-created one has
    no author to have written something unsafe on purpose.

    **Idempotent while a review is live.** A skill that is already `pending` or `listed`
    returns that publication rather than filing a second one — a double-submit filed two
    pending rows, and a skill listed twice appeared twice in the community library.
    """
    if skill.provenance is not SkillProvenance.USER_CREATED:
        raise errors.not_entitled()
    existing = (
        (
            await session.execute(
                select(SkillPublication)
                .where(
                    SkillPublication.skill_id == skill.id,
                    SkillPublication.status.in_(
                        (SkillPublicationStatus.PENDING, SkillPublicationStatus.LISTED)
                    ),
                )
                .order_by(SkillPublication.created_at.desc())
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        return existing
    publication = SkillPublication(skill_id=skill.id, status=SkillPublicationStatus.PENDING)
    session.add(publication)
    await session.flush()
    return publication


async def decide_publication(
    session: AsyncSession,
    publication: SkillPublication,
    *,
    reviewer_id: uuid.UUID | None,
    listed: bool,
    note: str | None,
) -> SkillPublication:
    """The internal review decision (§15.4) — a content quality/appropriateness
    review, explicitly not a re-litigation of whether the skill can do anything
    dangerous, which it structurally cannot (§15.2)."""
    publication.status = (
        SkillPublicationStatus.LISTED if listed else SkillPublicationStatus.REJECTED
    )
    publication.reviewer_id = reviewer_id
    publication.decision_note = note
    publication.decided_at = datetime.now(UTC)
    await session.flush()
    return publication


async def community_library(
    session: AsyncSession, *, limit: int, before: datetime | None
) -> list[Skill]:
    """Every publicly listed skill, newest first, cursor-paginated (§26.3).

    Filtered to `active`, belt and braces with the withdraw-on-switch: a skill its author
    switched off is not offered in the library, whatever state its listing is in.
    """
    query = (
        select(Skill)
        .join(SkillPublication, SkillPublication.skill_id == Skill.id)
        .where(
            SkillPublication.status == SkillPublicationStatus.LISTED,
            Skill.status == SkillStatus.ACTIVE,
        )
    )
    if before is not None:
        query = query.where(Skill.created_at < before)
    found = await session.execute(query.order_by(Skill.created_at.desc()).limit(limit))
    return list(found.scalars().all())


async def adopt(
    session: AsyncSession,
    published: Skill,
    *,
    adopting_user_id: uuid.UUID,
    subscription: Subscription,
) -> Skill:
    """Copy a published skill's body into a new row this student owns (§15.4).

    **The copy, not a reference.** `adopted_from_skill_id` records provenance only;
    nothing here or anywhere else reads the original again once this row exists, which
    is what makes a later edit by the original author invisible to every adopter.

    **Escape only** (founder, 2026-09-24). The copy is user-created, and a user-created
    skill is dormant below Escape (§15.5) — so adoption on a lower tier would hand the
    student a skill that is unusable on arrival. Refused up front with the entitlement
    error instead, which names what would make it work.
    """
    if entitlements_for(subscription).skills is not SkillAccess.USER_CREATED:
        raise errors.not_entitled()
    copy = Skill(
        owner_user_id=adopting_user_id,
        provenance=SkillProvenance.USER_CREATED,
        name=published.name,
        description=published.description,
        body=published.body,
        status=SkillStatus.ACTIVE,
        adopted_from_skill_id=published.id,
    )
    session.add(copy)
    await session.flush()
    return copy


__all__ = [
    "CATALOG_CLOSE",
    "CATALOG_OPEN",
    "SKILL_NAME_MAX_CHARACTERS",
    "SkillNotInvocableError",
    "adopt",
    "catalog_for",
    "catalog_message",
    "community_library",
    "create",
    "decide_publication",
    "resolve_invocation",
    "submit_for_review",
    "update",
    "usable_provenances",
]
