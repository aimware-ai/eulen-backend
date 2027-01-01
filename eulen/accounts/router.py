"""§26.2's Session routes: `GET /v1/me`, the two edits, the picture and the soft delete.

Every route is under §5.3's deny-by-default dependency. There is no signup route, no
sign-in route, no password-reset route and no OAuth callback: the identity provider hosts
all four (§5.2), and this backend never stores a password hash or mints a session
credential of its own.

**Each handler owns its transaction explicitly** rather than taking a session from a
`yield` dependency. FastAPI closes a `yield` dependency *after* the response has been
produced, so a commit that failed there would fail after the client had already been
told it succeeded. Opening the transaction in the handler puts the commit before
serialization, where a failure is still a `500` and not a lie.

**Nothing here re-checks authorization.** The principal is resolved once per request by
the dependency (§5.3), and every read below is scoped to `principal.user` — there is no
route that takes a user id, so there is no route on which a tenant filter can be
forgotten. That is a deliberate shape for the surface, not an accident of it being
small: §32.21 puts the security boundary in application code, and the cheapest way to
keep application code correct is to give it nothing to get wrong.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Final
from zoneinfo import available_timezones

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts import consent, content_language, errors, pictures, web_search
from eulen.accounts.copy import CONTEXT_CHANGED_SIGNAL
from eulen.accounts.dependencies import (
    DepartingPrincipalDep,
    Principal,
    PrincipalBeforeConsentDep,
    PrincipalDep,
    enforce_workload_limit,
    require_consent,
    runtime_of,
)
from eulen.accounts.entitlements import permits_reasoning
from eulen.accounts.institutions import administered_by
from eulen.accounts.models import Language, PictureSource, ProfilePicture, Role, User
from eulen.accounts.reasoning import ReasoningLevels, reasoning_levels
from eulen.accounts.schemas import (
    ConsentRequest,
    ConsentResponse,
    MeResponse,
    MyPictureResponse,
    OwnPictureResponse,
    PictureCapabilities,
    PreferencesPatch,
    ProfilePatch,
    ProfileResponse,
    ReferenceEntityResponse,
    SignalResponse,
)
from eulen.accounts.service import (
    PROFILE_INCOMPLETE,
    UNSET,
    IncompleteProfileError,
    NotInCatalogueError,
    ProfileEdit,
    apply_preference_edit,
    apply_profile_edit,
    load_reference_names,
    missing_from,
    soft_delete,
)
from eulen.data.engine import Database

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["session"])


def is_known_timezone(name: str) -> bool:
    """Whether `name` is a real IANA zone (§14.2, §17.2).

    Checked against `zoneinfo`'s own set rather than by constructing a `ZoneInfo`, because
    construction caches and a route that accepted arbitrary strings would let a caller
    populate that cache.

    §14.2 refuses a task whose timezone is unknown; a *stored* preference that only failed
    later would move the same refusal somewhere nobody is looking — a streak quietly
    computed in UTC rather than a settings edit that says no.
    """
    return name in available_timezones()


def _require_level(levels: ReasoningLevels, field: str, level: str) -> None:
    """Refuse a level the served model does not accept, as the request's own validation failure.

    Never mapped onto a neighbour (`accounts.reasoning`), and asked before any tier gate: a level
    that does not exist is invalid on every plan, which is a different answer from one a plan does
    not include.
    """
    if level not in levels.levels:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field} must be one of {list(levels.levels)}.",
        )


def _own(picture: ProfilePicture | None) -> OwnPictureResponse | None:
    if picture is None:
        return None
    return OwnPictureResponse(id=picture.id, source=picture.source)


def _consent(standing: consent.Standing) -> ConsentResponse:
    return ConsentResponse(
        required=standing.reason is not None,
        reason=standing.reason,
        version=consent.VERSION,
        accepted_version=standing.accepted_version,
        accepted_at=standing.accepted_at,
    )


async def _me(
    database: Database, user: User, levels: ReasoningLevels
) -> tuple[MeResponse, frozenset[Language]]:
    """Render one account in its own language, and say which languages that took.

    The reference names are read here rather than carried on the user object, because
    what a student sees for their university depends on the language they chose — the
    row is one thing, its presentation is two (§22.1). They are the only text in the body
    resolved into a language, so the languages returned are theirs (`Content-Language`,
    `content_language`): none when the account names neither.

    `institution_admin` is read in the same session, through the index on
    `institutions.admin_user_id`, so every route that returns the account says it the same way.
    """
    async with database.session() as session:
        university, major = await load_reference_names(
            session, user, arabic=user.preferred_language is Language.AR
        )
        picture = (await pictures.shown(session, [user.id])).get(user.id)
        institution_admin = await administered_by(session, user.id) is not None
        consent_standing = await consent.standing(session, user.id)

    languages = frozenset(name.language for name in (university, major) if name is not None)
    return MeResponse(
        id=user.id,
        email=user.email,
        email_verified=user.email_verified_at is not None,
        role=user.role if isinstance(user.role, Role) else None,
        display_name=user.display_name,
        picture=_own(picture),
        picture_suspended=user.picture_suspended_at is not None,
        presence_mode=user.presence_mode,
        residence=user.residence,
        country=user.country,
        university=(
            ReferenceEntityResponse(id=university[0], name=university[1])
            if university is not None
            else None
        ),
        major=(ReferenceEntityResponse(id=major[0], name=major[1]) if major is not None else None),
        academic_year=user.academic_year,
        university_unlisted=user.university_unlisted,
        profile_missing=missing_from(user),
        preferred_language=user.preferred_language,
        web_search_enabled=web_search.is_on(user, consent_standing),
        web_search_on_from=web_search.on_from(user, consent_standing, now=datetime.now(UTC)),
        sounds_enabled=user.sounds_enabled,
        reduce_motion=user.reduce_motion,
        auto_resume=user.auto_resume,
        reasoning_default=levels.resolve(user.reasoning_default),
        council_reasoning_default=levels.resolve(user.council_reasoning_default),
        timezone=user.timezone,
        study_reminder_time=user.study_reminder_time,
        institution_admin=institution_admin,
        consent=_consent(consent_standing),
        created_at=user.created_at,
    ), languages


async def _own_account(session: AsyncSession, principal: Principal) -> User:
    """The signed-in account's row, read again under its lock, for an edit.

    The principal's copy was read before this transaction began: an edit made on it would write
    back whatever another request has changed since, a deletion included.
    """
    user = await session.get(User, principal.user_id, with_for_update={"key_share": True})
    if user is None or user.deleted_at is not None:
        raise errors.account_deleted()
    return user


def _edit_from(patch: ProfilePatch) -> ProfileEdit:
    """Turn a validated body into an edit that distinguishes absent from null.

    Pydantic gives both fields the same Python value — `None` — so the only thing that
    separates "leave my major alone" from "I no longer have a major" is
    `model_fields_set`, which records the keys the client actually sent. Reading it here,
    once, is what keeps every handler below from having to remember the distinction.
    """
    present = patch.model_fields_set
    return ProfileEdit(
        country=patch.country if "country" in present else UNSET,
        role=patch.role if "role" in present else UNSET,
        display_name=patch.display_name if "display_name" in present else UNSET,
        residence=patch.residence if "residence" in present else UNSET,
        university_id=patch.university_id if "university_id" in present else UNSET,
        major_id=patch.major_id if "major_id" in present else UNSET,
        academic_year=patch.academic_year if "academic_year" in present else UNSET,
        university_unlisted=(
            patch.university_unlisted is True if "university_unlisted" in present else UNSET
        ),
    )


@router.get("/me", summary="The signed-in account")
async def read_me(request: Request, response: Response, principal: PrincipalDep) -> MeResponse:
    """Return the student's own account.

    `profile_missing` is §5.4's setup: what this account's role still requires, computed from the
    profile. The client asks for exactly that; no completion flag is stored (§32.24).
    """
    runtime = runtime_of(request)
    me, languages = await _me(runtime.database, principal.user, reasoning_levels(runtime.settings))
    content_language.mark(response.headers, languages)
    return me


@router.post("/me/consent", summary="Accept the Terms and the Privacy Policy")
async def give_consent(
    request: Request, principal: PrincipalBeforeConsentDep, body: ConsentRequest
) -> ConsentResponse:
    """§5.7: record what the person agreed to, in the version and language they were shown.

    Refused with `consent_version_outdated` where that version is not the one in force. Repeating
    it changes nothing: the first record of a version stands, and the answer is the same.
    """
    if body.version != consent.VERSION:
        raise errors.consent_version_outdated(consent.VERSION)
    async with runtime_of(request).database.session() as session:
        await _own_account(session, principal)
        standing = await consent.accept(session, principal.user_id, language=body.language)
    return _consent(standing)


@router.patch("/me/profile", summary="Update the profile")
async def update_profile(
    request: Request, response: Response, principal: PrincipalDep, patch: ProfilePatch
) -> ProfileResponse:
    """§5.4's one profile edit: setup sends it once, and Settings whenever something changes.

    A name or a residence can be sent alone. An edit of the studies — country, role, university,
    major or year — must leave everything the role needs, and is refused as `profile_incomplete`
    where it does not (`service.apply_profile_edit`).

    A university or major change additionally carries §5.6's acknowledgement back, so
    the client can render it in-thread. The retrieval scope follows the new value
    immediately — the next turn's silo selection reads the row this handler just wrote
    (§10.5) — and the acknowledgement is a fixed string, never a model call (§32.25).
    """
    database = runtime_of(request).database
    async with database.session() as session:
        # Under its lock, because the edit's fields are checked against one another: two edits at
        # once must not each check the profile the other is about to change.
        user = await _own_account(session, principal)
        try:
            update = await apply_profile_edit(session, user, _edit_from(patch))
        except NotInCatalogueError as error:
            raise errors.invalid_scope(str(error)) from error
        except IncompleteProfileError as error:
            raise errors.invalid_scope(str(error), code=PROFILE_INCOMPLETE) from error
        signal = update.context_signal
        session.expunge(user)

    signals: tuple[SignalResponse, ...] = ()
    if signal is not None:
        signals = (SignalResponse(name=CONTEXT_CHANGED_SIGNAL, message=signal),)
    levels = reasoning_levels(runtime_of(request).settings)
    me, languages = await _me(database, user, levels)
    content_language.mark(response.headers, languages | update.context_signal_languages)
    return ProfileResponse(me=me, signals=signals)


SETTABLE_BEFORE_CONSENT: Final = frozenset({"preferred_language", "timezone"})


@router.patch("/me/preferences", summary="Update preferences")
async def update_preferences(
    request: Request,
    response: Response,
    principal: PrincipalBeforeConsentDep,
    patch: PreferencesPatch,
) -> MeResponse:
    """Set the language strings are resolved by (§22.1), §9.5's reasoning dial, Council's own
    dial (§13.4), §10.9's web-search toggle, whether the client plays interface sounds (D4), and
    whether the client reduces motion beyond what the device asks for (D10).

    **The reasoning gate is enforced here, not rendered here.** On Idle, the most intensive
    level is visible but locked (§9.5): `GET /v1/capabilities` publishes the permitted levels so
    a client can show the lock honestly, and this route refuses the parameter if it arrives
    anyway — because a gate a client is trusted to apply is not a gate (§5.3). A level the
    served model does not accept is refused as invalid before the tier is asked.

    **Council's dial is a second, independent setting** (§13.4): the level a Council session is
    sized and run at (`agent.council.start`), stored apart so a student can run everyday Chat
    at one level and Council at another. It takes the same gate, and Council's own entitlement
    before it — a plan without Council is refused the setting rather than storing a control for
    a capability it does not have.

    Refused rather than silently downgraded. A student who asked for one level and was quietly
    given another would have a setting that lies to them, which is a worse outcome than a
    refusal that names the reason.

    **`web_search_enabled` is checked against nothing, and that is correct.** Web search is
    on every tier (`EULEN_UX_BLUEPRINT.md` §10.2); §18.2's separate quota is what differs,
    and it is enforced where the call is made rather than where the switch is flipped.
    Refusing the toggle for an Idle student would deny a capability their plan includes, and
    refusing it because their quota is spent would make a preference expire — a setting that
    silently reverts is the same lie as one that is silently downgraded.
    Sent at all, it is the person's own choice, which the default never overrides (§32.160).

    **`sounds_enabled` and `reduce_motion` are checked against nothing either.** Each is a
    presentation preference the client applies; neither changes anything a plan includes, so no
    plan has a reason to refuse it. **Nor is `auto_resume`**: it decides when a plan's own
    allowance is used, never how much of it there is.

    **Before consent, only the language, the time zone and turning web search off** (§5.7): the
    first is what the texts are read in, the app sends the second by itself, and the third only
    narrows what Eulen does. Turning it on is refused with everything else.
    """
    asked = patch.model_fields_set
    if patch.web_search_enabled is False:
        asked = asked - {"web_search_enabled"}
    if not asked <= SETTABLE_BEFORE_CONSENT:
        await require_consent(request, principal.user_id)
    levels = reasoning_levels(runtime_of(request).settings)
    capabilities = principal.entitlements.capabilities
    if patch.reasoning_default is not None:
        _require_level(levels, "reasoning_default", patch.reasoning_default)
        if not permits_reasoning(capabilities, patch.reasoning_default, levels):
            raise errors.not_entitled()
    if patch.council_reasoning_default is not None:
        _require_level(levels, "council_reasoning_default", patch.council_reasoning_default)
        # Council's own entitlement first: a plan without Council has no Council dial to set
        # (§13.5). Within it, the same tier ceiling as the Chat dial (§9.5).
        if not capabilities.council or not permits_reasoning(
            capabilities, patch.council_reasoning_default, levels
        ):
            raise errors.not_entitled()
    if patch.timezone is not None and not is_known_timezone(patch.timezone):
        raise errors.invalid_scope(f"{patch.timezone!r} is not a known IANA timezone.")
    if (
        patch.study_reminder_time is not None
        and patch.timezone is None
        and principal.user.timezone is None
    ):
        raise errors.invalid_scope("`study_reminder_time` needs the account's `timezone`.")

    database = runtime_of(request).database
    async with database.session() as session:
        user = await _own_account(session, principal)
        await apply_preference_edit(
            session,
            user,
            language=patch.preferred_language,
            reasoning_default=patch.reasoning_default,
            web_search_enabled=patch.web_search_enabled,
            sounds_enabled=patch.sounds_enabled,
            reduce_motion=patch.reduce_motion,
            auto_resume=patch.auto_resume,
            timezone_name=patch.timezone,
            council_reasoning_default=patch.council_reasoning_default,
            study_reminder_time=(
                patch.study_reminder_time
                if "study_reminder_time" in patch.model_fields_set
                else UNSET
            ),
        )
        session.expunge(user)

    me, languages = await _me(database, user, levels)
    content_language.mark(response.headers, languages)
    return me


@router.delete(
    "/me",
    summary="Delete the account",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_me(request: Request, principal: DepartingPrincipalDep) -> Response:
    """§4.6's account soft delete: self-service, immediate, and not a purge.

    The account and its content are hidden from the student's own view and from Eulen's
    future responses from this moment; the underlying data stays on the indefinite-
    retention posture the rest of the product already sets. That is the founder's
    decision (`EULEN_UX_BLUEPRINT.md` §9.9) and it keeps deletion consistent with the one
    retention model already decided rather than inventing a second.

    `204` with no body, and idempotent: a retry is the same request, not a second
    decision, so it does not move `deleted_at` and its departures do not run again — which
    is why the principal admits an account already deleted (`require_departing_principal`).

    The row is read again under its lock rather than merged from the principal: a retry sent
    while the first request was still running resolved its principal before that one
    committed, and merging that copy would write its `deleted_at = NULL` back over the
    committed instant and delete the account a second time. The lock is `FOR NO KEY UPDATE`,
    as `ledger.lock_account` takes it: the stronger form would also exclude the foreign-key
    check that an insert of this student's child rows takes, and whoever is making one may
    hold a study group or a thread that this deletion is waiting for.
    """
    async with runtime_of(request).database.session() as session:
        user = await session.get(User, principal.user.id, with_for_update={"key_share": True})
        if user is None:  # pragma: no cover — accounts are never removed, only marked deleted
            raise errors.unauthenticated()
        aftermath = await soft_delete(session, user, datetime.now(UTC))
    await aftermath()

    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------- the picture ---


async def _body_within(request: Request, limit: int) -> bytes:
    """The request body, refused with `picture_too_large` as soon as it passes `limit` bytes.

    Counted as it arrives rather than trusted from `Content-Length`, which a client may omit or
    misstate; a declared length over the limit is refused before a byte is read. The transport's
    own bound (`security.body_limit`) sits above this one and is never what answers."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdecimal() and int(declared) > limit:
        raise errors.picture_too_large(limit)
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > limit:
            raise errors.picture_too_large(limit)
    return bytes(received)


@router.get("/capabilities/pictures", summary="What a profile picture may be")
async def picture_capabilities(request: Request, principal: PrincipalDep) -> PictureCapabilities:
    """§16.6: the accepted types, the byte limit and the smallest side a picture upload may have,
    and the sizes pictures are served at — so a client refuses a file before sending it rather
    than after."""
    del principal  # Authenticated like every `/v1` read; the answer is the same for everyone.
    return PictureCapabilities(
        accepted_types=pictures.ACCEPTED_MEDIA_TYPES,
        max_bytes=runtime_of(request).settings.picture_max_bytes,
        min_side=pictures.MIN_PICTURE_SIDE,
        sizes=pictures.PICTURE_SIZES,
    )


@router.put(
    "/me/picture",
    summary="Upload a profile picture",
    # Read from the stream below, so FastAPI sees no body to describe.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {media_type: {} for media_type in pictures.ACCEPTED_MEDIA_TYPES},
        }
    },
)
async def upload_picture(request: Request, principal: PrincipalDep) -> MyPictureResponse:
    """§16.6: make the request body — a JPEG, PNG or WebP image, sent as it is — the account's
    picture, replacing any picture it uploaded before.

    The body is decoded and re-encoded into fixed sizes here, and only that is stored, so nothing
    of the original — its metadata, or anything else it carried — is kept or ever served
    (`accounts.pictures`). The type is decided by the bytes, not by `Content-Type` or a file name.
    The answer is the picture the account now shows, which is this one. Idempotent in effect: the
    same picture sent again leaves the same picture shown, under a new id.
    """
    runtime = runtime_of(request)
    # Refused before the body is read or decoded; `store` refuses again under the account's lock,
    # for a suspension that lands while this upload is being decoded.
    if principal.user.picture_suspended_at is not None:
        raise errors.picture_suspended()
    storage = runtime.storage
    if storage is None or not storage.is_configured():
        raise errors.pictures_unavailable()
    await enforce_workload_limit(
        request, principal, action="picture_upload", setting="picture_upload_rate_limit_per_hour"
    )
    limit = runtime.settings.picture_max_bytes
    data = await _body_within(request, limit)
    try:
        renditions = await pictures.render_async(data)
    except pictures.PictureRejectedError as error:
        if error.rejection is pictures.PictureRejection.TOO_LARGE:
            raise errors.picture_too_large(limit) from error
        if error.rejection is pictures.PictureRejection.TOO_SMALL:
            raise errors.picture_too_small(pictures.MIN_PICTURE_SIDE) from error
        raise errors.picture_rejected() from error
    try:
        picture = await pictures.store(
            runtime.database,
            storage,
            user_id=principal.user_id,
            source=PictureSource.UPLOAD,
            renditions=renditions,
        )
    except pictures.PictureStorageError as error:
        logger.warning("A profile picture could not be stored", exc_info=True)
        raise errors.pictures_unavailable() from error
    except pictures.PictureOwnerGoneError as error:
        raise errors.account_deleted() from error
    except pictures.PictureSuspendedError as error:
        raise errors.picture_suspended() from error
    return MyPictureResponse(picture=_own(picture))


@router.delete("/me/picture", summary="Remove the profile picture")
async def remove_picture(request: Request, principal: PrincipalDep) -> MyPictureResponse:
    """§16.6: remove the picture the account shows, and answer with the one it shows now.

    The upload where there is one, after which the picture the identity provider supplied shows
    if the account has it; otherwise the provider's picture, which is then never taken from the
    provider again for this account. Idempotent: with no picture, nothing changes and the answer
    says so.
    """
    runtime = runtime_of(request)
    storage = runtime.storage
    if storage is None or not storage.is_configured():
        raise errors.pictures_unavailable()
    remaining = await pictures.remove(
        runtime.database, storage, user_id=principal.user_id, at=datetime.now(UTC)
    )
    return MyPictureResponse(picture=_own(remaining))
