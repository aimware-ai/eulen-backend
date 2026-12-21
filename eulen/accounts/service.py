"""Account lifecycle: lazy creation, the profile edit, and the soft delete (§5.3–§5.6).

Three operations, and each has one property that would fail silently if it were not
written down here.

**Lazy creation happens on first authenticated request** (§5.3), so an OAuth signup that
never returns to the app leaves no orphan product state. It is also the moment §6.3's
ladder is evaluated and the moment `user.registered` is owed to Track A — so all of it
lands in **one transaction**: the `users` row, the `user_identities` row, the device
signal, and the outbox event. §23.3 requires the outbox row to be written in the same
transaction as the state change that caused it, and a registration that committed
without its event would be a student Track A never hears about.

**A concurrent first request must not create two accounts.** Two requests carrying the
same token can arrive at once — a client that fires several calls on load does exactly
this. `user_identities` is unique on `(provider, provider_subject)`, so one insert wins
and the loser re-reads rather than erroring.

**The profile edit is the whole of onboarding** (§5.4, §32.24). Every field is
independently optional, there is no completion flag, no step order, and no server-side
state machine. The one thing the edit does beyond writing columns is emit §5.6's
acknowledgement when university or major moved — a fixed, voice-reviewed string, never a
model call (§32.25).

**Deletion is soft** (§4.6), mirroring message deletion: hidden immediately from the
student's own view and from Eulen's future responses, with the underlying data staying on
the indefinite-retention posture the rest of the product already sets. There is no purge
job anywhere in this backend, and this is not the place one arrives.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, NamedTuple

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import catalogue
from eulen.accounts.copy import context_changed
from eulen.accounts.events.outbox import EventType, Outbox
from eulen.accounts.models import (
    Language,
    Major,
    Role,
    University,
    User,
    UserIdentity,
)
from eulen.accounts.reference import ReferenceResolver, display_language, display_name, fold
from eulen.security.abuse import (
    DISPOSABLE_DOMAIN,
    AbuseSignal,
    DeviceSignalRepository,
    RequestFingerprint,
)
from eulen.security.email_domains import (
    DisposableDomainRepository,
    EmailDomainClassification,
    email_domain,
    is_institutional,
)

logger = logging.getLogger(__name__)


class UnsetType:
    """The type of `UNSET`, so that "absent" is a type and not an untyped `object`.

    A distinct class rather than a bare sentinel because the fields below are unions
    with `None`, and `object` in that union would make every one of them `object` to a
    type checker — which is exactly the widening `mypy --strict` exists to refuse.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Final = UnsetType()
"""Sentinel separating "this field was not in the PATCH" from "this field was set to
null".

Both are legitimate and they mean opposite things: absent leaves a value alone, explicit
null clears it. Without the distinction a student could set their major and never unset
it, and `PATCH /v1/me/profile` would be the one endpoint in the API where a field is
write-once.
"""


@dataclass(frozen=True, slots=True)
class ProfileEdit:
    """One `PATCH /v1/me/profile` body, resolved from the wire.

    Each field is either `UNSET`, `None` (clear it) or a value. Held as a value object
    so the transaction below reads as a list of assignments rather than as a chain of
    `if "role" in body` checks.
    """

    role: Role | UnsetType | None = UNSET
    display_name: str | UnsetType | None = UNSET
    residence: str | UnsetType | None = UNSET
    university_id: uuid.UUID | UnsetType | None = UNSET
    major_id: uuid.UUID | UnsetType | None = UNSET


class NotInCatalogueError(ValueError):
    """A profile edit named a university or major the catalogue does not offer: an id that is not
    a curated row the student could have picked, or a major the university does not teach.

    Only a client that did not pick from the catalogue's own lists can send one, so it is refused
    rather than stored: the profile only ever names what the catalogue holds (`accounts.catalogue`).
    """

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"`{field}` is not one the catalogue offers.")


@dataclass(frozen=True, slots=True)
class ProfileUpdate:
    """What an edit changed, and what to tell the student about it."""

    user: User
    context_signal: str | None
    """§5.6's acknowledgement, or `None` when neither university nor major moved."""

    context_signal_languages: frozenset[Language] = frozenset()
    """The languages `context_signal` is written in: the account's, for its fixed wording, and
    each name it carries (`reference.display_language`). Empty when there is no signal."""


async def classify_email(session: AsyncSession, address: str) -> EmailDomainClassification:
    """Run §5.1's two checks against an address. Neither blocks anything."""
    domain = email_domain(address)
    return EmailDomainClassification(
        domain=domain,
        disposable=await DisposableDomainRepository(session).contains(domain),
        institutional=is_institutional(domain),
    )


async def find_by_identity(session: AsyncSession, provider: str, subject: str) -> User | None:
    """The account an external identity maps to, or `None`.

    Includes soft-deleted accounts. §4.6 hides a deleted account from its own view, and
    the caller is what renders that — resolving it to `None` here would instead make the
    next authenticated request create a *second* account for the same identity, which is
    the opposite of hiding one.
    """
    found = await session.execute(
        select(User)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(UserIdentity.provider == provider)
        .where(UserIdentity.provider_subject == subject)
        .limit(1)
    )
    return found.scalars().first()


async def create_account(
    session: AsyncSession,
    *,
    provider: str,
    subject: str,
    email: str,
    email_verified: bool,
    fingerprint: RequestFingerprint,
    now: datetime,
    signed_up_in: Language | None = None,
    name: str | None = None,
) -> User:
    """Create the account, its identity, its device signal and its Track A event.

    `signed_up_in` is the interface language the student signed up in: the verified token's
    `user_metadata.locale` for an email sign-up (`identity.sign_up_language`), and the first
    request's `Accept-Language` otherwise (`dependencies._provision`). When present it becomes the
    account's saved preference, so every string this backend emits — the account emails among
    them (§32.115) — keeps the language the student chose before they had an account. Absent, the
    column's default (`DEFAULT_LANGUAGE`) stands.

    `name` is the person's name as their identity provider gives it (`identity.provider_name`).
    When present it becomes the account's display name (§16.6): the name the people they share a
    study group with see them by, and what their initials are drawn from where they have no
    picture. The student changes or clears it like any other profile field; it is read only here,
    so a later sign-in never overwrites what they chose.

    One transaction, for the reason the module docstring gives. The caller supplies the
    session and owns the commit, so a failure anywhere in here leaves no half-created
    account behind.
    """
    classification = await classify_email(session, email)

    user = User(
        email=email,
        email_verified_at=now if email_verified else None,
        institutional_email_detected=classification.institutional,
    )
    if signed_up_in is not None:
        user.preferred_language = signed_up_in
    if name is not None:
        user.display_name = name
    session.add(user)
    await session.flush()

    session.add(
        UserIdentity(
            user_id=user.id,
            provider=provider,
            provider_subject=subject,
            linked_at=now,
        )
    )
    await session.flush()

    await DeviceSignalRepository(session).record(fingerprint, now, user_id=user.id)

    outbox = Outbox(session)
    await outbox.record(
        EventType.USER_REGISTERED,
        now,
        {
            "user_id": str(user.id),
            # §5.1: the sole reason this field is stored at all is that Track A's
            # `user.registered` carries it. It is never returned by the API.
            "institutional_email_detected": classification.institutional,
            # The published `user.registered` shape (§4 of the pinned
            # `docs/integration-eulen.md`). All three are null here by construction: the
            # profile is optional and filled later, if at all (§5.4), and a fresh account
            # has no role yet.
            "role": None,
            "university": None,
            "major": None,
        },
    )
    if classification.disposable:
        # §5.1: a disposable-domain hit is an abuse signal, never a rejection. The
        # account above has already been created, and deliberately.
        await outbox.record(
            EventType.ABUSE_FLAG_RAISED,
            now,
            {
                # The published `abuse.flag_raised` shape. The contract's four signals have
                # no disposable-domain value, so it is the email-verification one, with the
                # cause as its detail (`AbuseSignal.EMAIL_VERIFICATION_FAILED`).
                "signal": AbuseSignal.EMAIL_VERIFICATION_FAILED.value,
                "user_id": str(user.id),
                "detail": DISPOSABLE_DOMAIN,
            },
        )

    logger.info("Account created", extra={"user_id": str(user.id)})
    return user


async def record_blocked_signup(
    session: AsyncSession,
    *,
    fingerprint: RequestFingerprint,
    signal: AbuseSignal,
    now: datetime,
) -> None:
    """Record a signup §6.3's ladder refused, and tell Track A.

    The device signal is recorded with no account, which is what `observed_user_id`
    being nullable is for: a refused signup that left no trace would make the very next
    attempt from the same device look like a first one, and the ladder would never
    escalate past its first rung.
    """
    await DeviceSignalRepository(session).record(fingerprint, now, user_id=None)
    await Outbox(session).record(
        EventType.ABUSE_FLAG_RAISED,
        now,
        {"signal": signal.value, "user_id": None, "detail": None},
    )
    logger.warning("Signup refused by an abuse control", extra={"abuse_signal": signal.value})


async def apply_profile_edit(session: AsyncSession, user: User, edit: ProfileEdit) -> ProfileUpdate:
    """Apply §5.4's independently-optional fields and resolve §5.6's acknowledgement.

    No field is required by another. That is the concrete meaning of "optional and
    non-blocking": a student who sets only a name is in exactly as valid a state as one who set
    everything, and the absence of a step order here is what §32.24 means by there being no state
    machine. **One field is checked against another, only when both are held:** a major is one the
    university offers (`catalogue.offers`). A major on its own, with no university, is any the
    catalogue holds. Naming a university that does not offer the major held clears the major,
    because the student could not have picked it there; naming such a major beside a university
    is refused (`NotInCatalogueError`).

    **A change of university or major writes nothing to memory** (§11.7). What a fact
    depends on is recorded when it is learned and compared with the profile when it is read,
    so this edit only has to leave the profile true. It does two things for that design: it
    treats an edit that reaches the entity already held — the same institution under another
    spelling — as no change at all, and it stamps `context_changed_at` when the ids really
    move, so the extraction job can tell a turn written before the move from one written
    after it.
    """
    resolver = ReferenceResolver(session)
    arabic = user.preferred_language is Language.AR
    changed_university: str | None = None
    changed_major: str | None = None
    named: set[Language] = set()
    university = await _picked(
        session, University, edit.university_id, user.university_id, "university_id"
    )
    major = await _picked(session, Major, edit.major_id, user.major_id, "major_id")
    # Before anything is compared or written: a student still on a row that curation has since
    # folded into the one they just picked moves with everything tied to it, and has not changed
    # context. Importing the catalogue folds too (`reference.fold`); this is the edit that raced it.
    if await resolver.superseded(University, user.university_id, university) or (
        await resolver.superseded(Major, user.major_id, major)
    ):
        await fold(session)
        await session.refresh(user, ["university_id", "major_id"])
    held_university, held_major = user.university_id, user.major_id

    if edit.role is not UNSET:
        user.role = edit.role if isinstance(edit.role, Role) else None
    if edit.display_name is not UNSET:
        user.display_name = edit.display_name if isinstance(edit.display_name, str) else None
    if edit.residence is not UNSET:
        user.residence = edit.residence if isinstance(edit.residence, str) else None

    if edit.university_id is not UNSET:
        if university is None:
            user.university_id = None
        elif not await resolver.same(University, held_university, university):
            user.university_id = university.id
            changed_university = display_name(university, arabic)
            named.add(display_language(university, arabic))

    if edit.major_id is not UNSET:
        if major is None:
            user.major_id = None
        elif not await resolver.same(Major, held_major, major):
            user.major_id = major.id
            changed_major = display_name(major, arabic)
            named.add(display_language(major, arabic))

    if (
        user.major_id is not None
        and user.university_id is not None
        and (user.major_id != held_major or user.university_id != held_university)
    ):
        offered = await catalogue.offers(session, user.university_id, user.major_id)
        if not offered:
            if edit.major_id is not UNSET:
                raise NotInCatalogueError("major_id")
            user.major_id = None

    await session.flush()
    if user.university_id != held_university or user.major_id != held_major:
        # The database's own clock, because the instant is compared with
        # `messages.created_at`, which the database stamps: two clocks that can disagree by
        # a second would misfile a fact from a turn sent just before the change.
        await session.execute(
            update(User).where(User.id == user.id).values(context_changed_at=func.now())
        )
        logger.info(
            "Student context changed",
            extra={
                "university_changed": user.university_id != held_university,
                "major_changed": user.major_id != held_major,
            },
        )
    signal = context_changed(
        user.preferred_language, university=changed_university, major=changed_major
    )
    return ProfileUpdate(
        user=user,
        context_signal=signal,
        context_signal_languages=(
            frozenset({user.preferred_language, *named}) if signal is not None else frozenset()
        ),
    )


async def _picked[Picked: (University, Major)](
    session: AsyncSession,
    entity: type[Picked],
    picked: uuid.UUID | UnsetType | None,
    held: uuid.UUID | None,
    field: str,
) -> Picked | None:
    """The university or major an edit picked, or `None` for absent or cleared.

    A curated row, which is what the catalogue's lists offer, or the one the student already
    holds — re-saving a profile must never refuse what it already says.
    """
    if not isinstance(picked, uuid.UUID):
        return None
    row = await session.get(entity, picked)
    if row is None or not (row.curated or row.id == held):
        raise NotInCatalogueError(field)
    return row


async def apply_preference_edit(
    session: AsyncSession,
    user: User,
    *,
    language: Language | None,
    reasoning_default: str | None,
    web_search_enabled: bool | None,
    sounds_enabled: bool | None = None,
    reduce_motion: bool | None = None,
    timezone_name: str | None = None,
    council_reasoning_default: str | None = None,
    auto_resume: bool | None = None,
) -> User:
    """Apply whichever preferences the request actually carried (§22.1, §9.5, §10.9).

    `None` means absent, not cleared. No preference here has an unset state — every string
    is emitted in some language, every turn is generated at some intensity, and every turn
    either may reach the open web or may not, the client either plays its interface sounds or
    does not (D4), it either reduces motion or follows the device (D10), and work the window could
    not hold either waits for it or is refused (2026-12-13) — so there is
    nothing for a `null` to mean, and a body that omits a field is a body that is not talking
    about it.

    **The reasoning tier gate is checked before this is called**, in the route, where the
    refusal can be the typed entitlement error §26.3 requires — for both dials, Chat's and
    Council's (§13.4). Doing it here would put the check inside the transaction that writes
    the value, which is one place too late to refuse and one place too early to explain.

    **Web search carries no tier gate at all, and its absence is the decision.** Every tier
    includes it — Idle capped, Plus higher, Pro highest (`EULEN_UX_BLUEPRINT.md` §10.2)
    — and what differs is the separate quota of §18.2, enforced where the call is actually
    made. A gate here would refuse a capability every plan carries.
    """
    if language is not None:
        user.preferred_language = language
    if reasoning_default is not None:
        user.reasoning_default = reasoning_default
    if council_reasoning_default is not None:
        user.council_reasoning_default = council_reasoning_default
    if web_search_enabled is not None:
        user.web_search_enabled = web_search_enabled
    if sounds_enabled is not None:
        user.sounds_enabled = sounds_enabled
    if reduce_motion is not None:
        user.reduce_motion = reduce_motion
    if auto_resume is not None:
        user.auto_resume = auto_resume
    if timezone_name is not None:
        # §14.2's stored default and §17.2's local-day source, one column. Validated in
        # the route rather than here, so an unrecognised zone is a typed refusal rather
        # than a database write that only misbehaves at the next streak read.
        user.timezone = timezone_name
    await session.flush()
    return user


Aftermath = Callable[[], Awaitable[None]]
"""What a departure needs done once the deletion has committed."""

AccountDeparture = Callable[[AsyncSession, uuid.UUID, datetime], Awaitable[Aftermath]]
"""What a package that depends on `accounts` does when an account is deleted: work done in
    the deletion's own transaction, and the `Aftermath` to run after it commits."""


_departure: AccountDeparture | None = None


def register_departure(departure: AccountDeparture | None) -> None:
    """Make `departure` the process's account-deletion hook. `None` unregisters it.

    `accounts` is the layer every other package depends on, so it cannot import the one
    that owns study groups; the same reason `accounts.events.streams` is a registration rather
    than a parameter on every write path that reaches it. Registered once, where the
    application is assembled (`eulen/main.py`).
    """
    global _departure
    _departure = departure


def compose_departures(*departures: AccountDeparture) -> AccountDeparture:
    """One hook that runs several, for the single slot `register_departure` offers.

    Each departure does its work in the deletion's own transaction, in the order given; their
    aftermaths then run after the commit, **each on its own**: one that fails is logged and the
    next still runs, because they are unrelated cleanups (telling a thread's watchers, revoking a
    vendor grant) and none of them is a reason for another not to happen.
    """

    async def leave(session: AsyncSession, user_id: uuid.UUID, at: datetime) -> Aftermath:
        aftermaths = [await departure(session, user_id, at) for departure in departures]

        async def after() -> None:
            for aftermath in aftermaths:
                try:
                    await aftermath()
                except Exception:
                    logger.warning("An account-deletion aftermath failed", exc_info=True)

        return after

    return leave


async def _nothing() -> None:
    return None


async def soft_delete(session: AsyncSession, user: User, now: datetime) -> Aftermath:
    """§4.6's account soft delete. Idempotent. Returns what to run once it has committed.

    Idempotent because a second `DELETE /v1/me` must not move the instant: `deleted_at`
    records when the student asked, and a retry — a flaky connection, a double-tapped
    button — is the same request, not a second decision.

    **The deletion and the account's departure from its study groups are one transaction**
    (`AccountDeparture`): an account marked deleted that still held a group's seat, or a
    group whose owner was deleted and which nobody could any longer moderate, is a state a
    failure between the two writes would otherwise leave behind.
    """
    if user.deleted_at is not None:
        return _nothing
    user.deleted_at = now
    await session.flush()
    aftermath = await _departure(session, user.id, now) if _departure is not None else _nothing
    logger.info("Account soft-deleted", extra={"user_id": str(user.id)})
    return aftermath


class ReferenceName(NamedTuple):
    """A university or major as a reader sees it: its id, its name, and the language that name
    is in (`reference.display_language`: English where an Arabic name is missing)."""

    id: uuid.UUID
    name: str
    language: Language


async def load_reference_names(
    session: AsyncSession, user: User, arabic: bool
) -> tuple[ReferenceName | None, ReferenceName | None]:
    """The student's university and major, named in their language where a name exists in it.

    Loaded on demand rather than through ORM relationships. A relationship would emit
    these reads on attribute access from anywhere in the codebase, including inside a
    serializer — which is how a per-request query becomes a per-row one.
    """
    university: ReferenceName | None = None
    major: ReferenceName | None = None

    if user.university_id is not None:
        row = await session.get(University, user.university_id)
        if row is not None:
            university = ReferenceName(
                row.id, display_name(row, arabic), display_language(row, arabic)
            )
    if user.major_id is not None:
        major_row = await session.get(Major, user.major_id)
        if major_row is not None:
            major = ReferenceName(
                major_row.id, display_name(major_row, arabic), display_language(major_row, arabic)
            )
    return university, major
