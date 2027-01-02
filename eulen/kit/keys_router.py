"""Managing Eulen Kit keys in the app (§26.2): `/v1/kit`, with a session, never with a key.

Making a key asks for everything using one does: a plan that includes the Kit, a verified email and
the texts accepted. **Seeing keys and ending them asks for none of it**, because a person whose plan
paused must still be able to see what they left open and close it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import IntEnum
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, field_validator

from eulen.accounts import errors, kit_keys
from eulen.accounts.dependencies import (
    ConsumingPrincipalDep,
    Principal,
    PrincipalBeforeConsentDep,
    PrincipalDep,
    runtime_of,
)
from eulen.accounts.entitlements import capacities_for
from eulen.accounts.kit_keys import KitKey, KitKeyStatus
from eulen.accounts.metering import Pool
from eulen.kit import files, runners, usage
from eulen.kit.usage import Tally


async def _offered(request: Request) -> None:
    """`404` where this deployment does not serve the Kit, before anything else is asked."""
    if not runtime_of(request).settings.kit_enabled:
        raise errors.not_found()


router = APIRouter(prefix="/v1/kit", tags=["kit"], dependencies=[Depends(_offered)])

KeyName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=kit_keys.MAX_NAME_CHARACTERS),
]


def _ahead(value: datetime | None) -> datetime | None:
    if value is not None and value <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return value


class Period(IntEnum):
    """How many days of use are shown, today included."""

    WEEK = 7
    MONTH = 30


class KeyRequest(BaseModel):
    """A key to create."""

    model_config = ConfigDict(extra="forbid")

    name: KeyName
    knows_me: bool = False
    """Whether answers given through it may draw on the owner's Library, memory and profile. Off
    unless chosen, so a key placed in a shared tool gives nothing of its owner away."""

    expires_at: AwareDatetime | None = None
    """When it stops working. Null for never."""

    _in_the_future = field_validator("expires_at")(_ahead)


class KeyPatch(BaseModel):
    """What to change. A field left out is left as it is; `expires_at: null` removes the end."""

    model_config = ConfigDict(extra="forbid")

    name: KeyName | None = None
    knows_me: bool | None = None
    expires_at: AwareDatetime | None = None

    _in_the_future = field_validator("expires_at")(_ahead)


class KeyResponse(BaseModel):
    """One key, without its secret."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    last_four: str
    """The secret's last four characters, to tell one key from another."""

    knows_me: bool
    status: KitKeyStatus
    """`paused` while the plan does not include the Kit: it works again by itself on one that
    does. `expired` can be undone with a later `expires_at`. `revoked` is for good."""

    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    """To the minute."""


class NewKeyResponse(KeyResponse):
    """The key just created, with its secret."""

    secret: str
    """Shown this once. Eulen keeps nothing it could be read back from."""


class TallyResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    requests: int
    failures: int
    share: float
    """The part of what the plan allows over the period that these took: 0.25 is a quarter. Of the
    `general` allowance `GET /v1/usage` shows. Searches of the web are not in it."""


class KeyUsageResponse(TallyResponse):
    key_id: uuid.UUID


class ExperienceUsageResponse(TallyResponse):
    experience: str


class DayUsageResponse(TallyResponse):
    day: date


class FailureResponse(BaseModel):
    """One request that failed. Never what it asked."""

    model_config = ConfigDict(frozen=True)

    at: datetime
    key_id: uuid.UUID
    experience: str
    code: str
    reference: str | None
    """The id its response carried, to quote when asking for help."""


class KitUsageResponse(BaseModel):
    """`GET /v1/kit/usage`."""

    model_config = ConfigDict(frozen=True)

    days: int
    total: TallyResponse
    keys: tuple[KeyUsageResponse, ...]
    """The keys that were used, most used first. A revoked key is still named by its usage."""

    experiences: tuple[ExperienceUsageResponse, ...]
    by_day: tuple[DayUsageResponse, ...]
    """Every day of the period, oldest first, in the account's own time zone."""

    latest_failures: tuple[FailureResponse, ...]


def _key(principal: Principal, key: KitKey) -> KeyResponse:
    return KeyResponse(
        id=key.id,
        name=key.name,
        last_four=key.last_four,
        knows_me=key.knows_me,
        status=kit_keys.status_of(
            key, entitled=kit_keys.includes_kit(principal.entitlements), now=datetime.now(UTC)
        ),
        created_at=key.created_at,
        expires_at=key.expires_at,
        last_used_at=key.last_used_at,
    )


@router.post("/keys", status_code=status.HTTP_201_CREATED, summary="Create an Eulen Kit key")
async def create_key(
    request: Request, principal: ConsumingPrincipalDep, body: KeyRequest
) -> NewKeyResponse:
    """The only answer that holds the secret. `kit_key_limit` at ten keys that still work."""
    if not kit_keys.includes_kit(principal.entitlements):
        raise errors.not_entitled()
    async with runtime_of(request).database.session() as session:
        key, secret = await kit_keys.create(
            session,
            principal.user_id,
            name=body.name,
            knows_me=body.knows_me,
            expires_at=body.expires_at,
            now=datetime.now(UTC),
        )
        return NewKeyResponse(**dict(_key(principal, key)), secret=secret)


@router.get("/keys", summary="List Eulen Kit keys")
async def list_keys(request: Request, principal: PrincipalDep) -> list[KeyResponse]:
    """Newest first, revoked ones included, on every plan."""
    async with runtime_of(request).database.session() as session:
        found = await kit_keys.listed(session, principal.user_id)
        return [_key(principal, key) for key in found]


@router.patch("/keys/{key_id}", summary="Change an Eulen Kit key")
async def update_key(
    request: Request, principal: PrincipalDep, key_id: uuid.UUID, body: KeyPatch
) -> KeyResponse:
    """Its name, its end, and **Knows me**. Turned on, that applies from the key's next request.
    Turned off, it also closes what the key was answered while it was on: that can no longer be read
    or continued through the key, and what is still being answered stops. A revoked key is
    `not_found`: there is nothing left to change. Giving an expired key a later end makes it work
    again, and takes a place as a new one does."""
    async with runtime_of(request).database.session() as session:
        key = await kit_keys.owned(session, principal.user_id, key_id, to_change=True)
        if key.revoked_at is not None:
            raise errors.not_found()
        forgotten = key.knows_me and body.knows_me is False
        if body.name is not None:
            key.name = body.name
        if body.knows_me is not None:
            key.knows_me = body.knows_me
        if "expires_at" in body.model_fields_set:
            await kit_keys.set_end(session, key, body.expires_at, now=datetime.now(UTC))
        await session.flush()
        answer = _key(principal, key)
    if forgotten:
        await runners.stop_all(request, principal, key_id, knowing=True)
    return answer


@router.delete("/keys/{key_id}", summary="Revoke an Eulen Kit key")
async def revoke_key(
    request: Request, principal: PrincipalBeforeConsentDep, key_id: uuid.UUID
) -> KeyResponse:
    """For good, and at once: what it has running stops, charged for what was done, and the files
    it brought are deleted. Revoking a revoked key only finishes any of that still left to do."""
    async with runtime_of(request).database.session() as session:
        key = await kit_keys.owned(session, principal.user_id, key_id, to_change=True)
        if key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            await session.flush()
        answer = _key(principal, key)
    # Once it is committed, so nothing can begin or arrive behind this.
    await runners.stop_all(request, principal, key_id)
    await files.free(request, key_id)
    return answer


@router.get("/usage", summary="What Eulen Kit keys were used for")
async def read_usage(
    request: Request,
    principal: PrincipalDep,
    days: Period = Period.WEEK,
    key_id: Annotated[uuid.UUID | None, Query()] = None,
) -> KitUsageResponse:
    """Counts, shares of the allowance and the latest failures, for every key or one. Never
    anything that was asked or answered."""
    runtime = runtime_of(request)
    async with runtime.database.session() as session:
        if key_id is not None:
            await kit_keys.owned(session, principal.user_id, key_id)
        used = await usage.used(
            session,
            principal.user_id,
            days=days,
            timezone=ZoneInfo(principal.user.timezone or "UTC"),
            now=datetime.now(UTC),
            key_id=key_id,
        )
    # The plan held rather than the one in force: a paused plan's usage was made on it.
    five_day = capacities_for(
        runtime.settings, principal.entitlements.held_tier, Pool.GENERAL
    ).five_day

    allowed = five_day * Decimal(days) / 5

    def tally(one: Tally) -> dict[str, float]:
        return {
            "requests": one.requests,
            "failures": one.failures,
            "share": round(float(one.credits / allowed), 4) if allowed else 0.0,
        }

    return KitUsageResponse(
        days=days,
        total=TallyResponse.model_validate(tally(used.total)),
        keys=tuple(
            KeyUsageResponse.model_validate({"key_id": key, **tally(one)})
            for key, one in sorted(used.keys.items(), key=lambda each: -each[1].requests)
        ),
        experiences=tuple(
            ExperienceUsageResponse.model_validate({"experience": name, **tally(one)})
            for name, one in sorted(used.experiences.items(), key=lambda each: -each[1].requests)
        ),
        by_day=tuple(
            DayUsageResponse.model_validate({"day": day, **tally(one)})
            for day, one in used.days.items()
        ),
        latest_failures=tuple(
            FailureResponse(
                at=failed.created_at,
                key_id=failed.kit_key_id,
                experience=failed.experience,
                code=failed.error_code or errors.ErrorCode.PROVIDER_UNAVAILABLE.value,
                reference=failed.reference,
            )
            for failed in used.failures
        ),
    )


__all__ = ["router"]
