"""The administrative surface's picture moderation (§16.6): remove an account's picture, suspend and
restore its ability to set one, and read what was done.

Joins the machine-only surface `billing.admin` opened (§19.6), as `retention.admin` does: outside
`/v1` and the published schema, signed with the operator secret over the whole request
(`security.signed_requests`), refused outright where `ADMIN_API_SECRET` is absent, and every change
names the operator and the evidence they acted on (`picture_moderations`). A picture is shown to the
people a student studies with, so taking one down is an operator's act on a report, never a
student's route against another student.

**Every act is idempotent.** A removal from an account with no picture, a second suspension and a
restoration of an account not suspended change nothing and record nothing; the answer says so
(`changed`), so an operator whose request may not have landed simply sends it again.

**A removal reaches open screens at once.** Everyone who may see the account — its own sessions
and the people it shares a live group with — is sent a `picture` event naming the picture now
shown (none), and the picture route answers `not_found` for the removed one from that moment;
nothing a client kept is shown without asking it again (`Cache-Control: no-cache`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from eulen.accounts import pictures
from eulen.accounts.dependencies import runtime_of as accounts_runtime_of
from eulen.accounts.models import PictureModerationAction, PictureSource
from eulen.agent.runtime import runtime_of
from eulen.data.base import shown, unknown_label
from eulen.security.signed_requests import operator_signature

router = APIRouter(prefix="/internal/v1/admin", tags=["internal"], include_in_schema=False)

Operator = Annotated[str, Field(min_length=1, max_length=200)]
"""Who is acting, as the operator's tooling names them; the signature is what attests it."""

Evidence = Annotated[str, Field(min_length=1, max_length=2000)]
"""What the operator relied on: the report, ticket or decision the act answers."""


class ModerationRequest(BaseModel):
    """Who is acting, and on what."""

    model_config = ConfigDict(extra="forbid")

    operator: Operator
    evidence: Evidence


class HeldPictureResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    picture_id: uuid.UUID
    source: PictureSource
    created_at: datetime


class ModerationRecordResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: PictureModerationAction | Literal["unknown"]
    """What the operator did, or `unknown` for an act this release does not know (a row a later
    release wrote, read after a rollback); `unknown_action` then says what was stored."""

    unknown_action: str | None
    """The stored act exactly as it is, when `action` is `unknown`; null otherwise."""

    operator: str
    evidence: str
    at: datetime


class PictureModerationResponse(BaseModel):
    """An account's pictures as an operator reads them."""

    model_config = ConfigDict(frozen=True)

    user_id: uuid.UUID
    pictures: list[HeldPictureResponse]
    """What the account holds: its upload and its provider's, at most one of each. The upload is
    the one shown where there is one."""

    suspended_at: datetime | None
    history: list[ModerationRecordResponse]
    """Every operator act on the account's pictures, newest first."""


class ModerationOutcomeResponse(BaseModel):
    """What an act did, and the account's pictures as they now stand."""

    model_config = ConfigDict(frozen=True)

    changed: bool
    """False for an act that found nothing to do, which records nothing."""

    removed: list[uuid.UUID]
    """The pictures this act removed; each now answers `not_found`."""

    account: PictureModerationResponse


def _admin_secret(request: Request) -> str | None:
    return accounts_runtime_of(request).settings.admin_api_secret


require_signed_request = operator_signature(_admin_secret, surface="admin")
"""Refuse anything that is not a valid signed request to the administrative surface, before its
payload is parsed — the same check, over the same secret, as `billing.admin`'s."""

SignedRequest = Depends(require_signed_request)


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND)


def _invalid(error: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error))


async def _account(request: Request, user_id: uuid.UUID) -> PictureModerationResponse:
    try:
        state = await pictures.moderation_state(runtime_of(request).database, user_id)
    except pictures.PictureAccountNotFoundError as error:
        raise _not_found() from error
    return PictureModerationResponse(
        user_id=user_id,
        pictures=[
            HeldPictureResponse(picture_id=held.id, source=held.source, created_at=held.created_at)
            for held in state.pictures
        ],
        suspended_at=state.suspended_at,
        history=[
            ModerationRecordResponse(
                action=shown(act.action),
                unknown_action=unknown_label(act.action),
                operator=act.operator,
                evidence=act.evidence,
                at=act.created_at,
            )
            for act in state.history
        ],
    )


@router.get(
    "/accounts/{user_id}/picture",
    summary="An account's pictures and their moderation",
    dependencies=[SignedRequest],
)
async def account_pictures(request: Request, user_id: uuid.UUID) -> PictureModerationResponse:
    """What the account holds, whether it is suspended, and every operator act on its pictures.
    `404` for an account that does not exist or was deleted."""
    return await _account(request, user_id)


@router.post(
    "/accounts/{user_id}/picture/remove",
    summary="Remove an account's picture",
    dependencies=[SignedRequest],
)
async def remove_account_picture(
    request: Request, user_id: uuid.UUID, body: ModerationRequest
) -> ModerationOutcomeResponse:
    """Remove every picture the account holds — its upload and its identity provider's — so it
    shows initials; the stored objects are deleted. Everyone who may see the account is told at
    once. Does not stop the account choosing another: suspend it for that."""
    runtime = runtime_of(request)
    if runtime.storage is None or not runtime.storage.is_configured():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    try:
        outcome = await pictures.remove_by_operator(
            runtime.database,
            runtime.storage,
            user_id=user_id,
            operator=body.operator,
            evidence=body.evidence,
        )
    except pictures.PictureAccountNotFoundError as error:
        raise _not_found() from error
    except ValueError as error:
        raise _invalid(error) from error
    if outcome.changed and runtime.presence is not None:
        await runtime.presence.picture_changed(user_id, None)
    return ModerationOutcomeResponse(
        changed=outcome.changed,
        removed=list(outcome.removed),
        account=await _account(request, user_id),
    )


async def _suspension(
    request: Request, user_id: uuid.UUID, body: ModerationRequest, *, suspended: bool
) -> ModerationOutcomeResponse:
    try:
        outcome = await pictures.set_suspension(
            runtime_of(request).database,
            user_id=user_id,
            suspended=suspended,
            operator=body.operator,
            evidence=body.evidence,
            at=datetime.now(UTC),
        )
    except pictures.PictureAccountNotFoundError as error:
        raise _not_found() from error
    except ValueError as error:
        raise _invalid(error) from error
    return ModerationOutcomeResponse(
        changed=outcome.changed, removed=[], account=await _account(request, user_id)
    )


@router.post(
    "/accounts/{user_id}/picture/suspend",
    summary="Suspend an account's ability to set a picture",
    dependencies=[SignedRequest],
)
async def suspend_account_picture(
    request: Request, user_id: uuid.UUID, body: ModerationRequest
) -> ModerationOutcomeResponse:
    """From now on the account's uploads are refused (`picture_suspended`) and its identity
    provider's picture is neither fetched nor stored. The picture it shows now stays until it is
    removed (`/picture/remove`)."""
    return await _suspension(request, user_id, body, suspended=True)


@router.post(
    "/accounts/{user_id}/picture/restore",
    summary="Restore an account's ability to set a picture",
    dependencies=[SignedRequest],
)
async def restore_account_picture(
    request: Request, user_id: uuid.UUID, body: ModerationRequest
) -> ModerationOutcomeResponse:
    """Lift a suspension. Nothing else changes: an account with no picture keeps showing initials
    until it chooses one, or its provider offers a new one at a later sign-in."""
    return await _suspension(request, user_id, body, suspended=False)


__all__ = ["router"]
