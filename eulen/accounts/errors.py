"""Typed, honest, bilingual API errors (§26.3, §22.1).

**Errors are typed and honest. Never a generic 500 where a specific truth exists.** §26.3
enumerates the distinctions that must survive to the client — not entitled, window
exhausted, unverified email, queued, provider failure, retrieval-source degraded — and
this module carries them for the whole API. A new refusal extends `ErrorCode`; it does
not invent a second error shape, because a client that has to recognise two failure
envelopes recognises neither reliably.

**Two fields, and the split matters.** `code` is stable, machine-readable and never
translated: it is what a client branches on. `message` is authored, bilingual, and never
parsed: it is what a student reads. Conflating them produces the familiar failure where
a client string-matches an error message and breaks when the copy is improved.

**Nothing here discloses internals** (§21.2, §26.3). No model name, no retrieval tier, no
silo identity, no tool name, no vendor, and no distinction between rejection causes that
would only be useful to someone probing the boundary.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from enum import StrEnum
from typing import Final

from fastapi import Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, GetJsonSchemaHandler, JsonValue
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from eulen.accounts import content_language
from eulen.accounts.copy import (
    ACCOUNT_CLOSED,
    ACCOUNT_DELETED,
    ACCOUNT_RESTRICTED,
    ACCOUNT_SUSPENDED,
    ACTIVATION_KEY_INVALID,
    ALREADY_MEMBER,
    ALREADY_SUBSCRIBED,
    ALREADY_SUBSCRIBED_REDEEM,
    ANSWER_IN_PROGRESS,
    ATTACHMENT_REJECTED,
    ATTACHMENT_TOO_LARGE,
    BILLING_UNAVAILABLE,
    CAPTCHA_REQUIRED,
    CONFIRMATION_REQUIRED,
    CONSENT_REQUIRED,
    CONSENT_VERSION_OUTDATED,
    CONTEXT_TOO_LARGE,
    COST_CEILING_REACHED,
    COST_CEILING_REACHED_WITH_OVERAGE,
    DEEP_RESEARCH_ALLOWANCE_EXHAUSTED,
    EMAIL_UNVERIFIED,
    FREE_ALLOWANCE_EXHAUSTED,
    KIT_KEY_EXPIRED,
    KIT_KEY_INVALID,
    KIT_KEY_LIMIT,
    KIT_KEY_PAUSED,
    MEMORY_FULL,
    NO_BILLING_ACCOUNT,
    NOT_EDITABLE,
    NOT_ENTITLED,
    NOT_FOUND,
    NOT_GROUP_OWNER,
    OVERAGE_UNAVAILABLE,
    PASSAGE_NOT_IN_FILE,
    PICTURE_REJECTED,
    PICTURE_SUSPENDED,
    PICTURE_TOO_LARGE,
    PICTURE_TOO_SMALL,
    PICTURES_UNAVAILABLE,
    PROVIDER_UNAVAILABLE,
    QUEUE_FULL,
    READ_ONLY,
    SEAT_ALREADY_HELD,
    STEER_NOT_PERMITTED,
    STORAGE_FULL,
    STUDY_GROUP_FULL,
    STUDY_GROUP_LIMIT,
    TOO_MANY_ACTIONS,
    TURN_ALREADY_STARTED,
    UNAUTHENTICATED,
    VERSION_CONFLICT,
    WINDOW_EXHAUSTED_GENERAL,
    WINDOW_EXHAUSTED_GENERAL_WITH_OVERAGE,
    WINDOW_EXHAUSTED_WEB_SEARCH,
    WINDOW_EXHAUSTED_WEB_SEARCH_WITH_OVERAGE,
    LocalisedText,
    language_from_accept,
)
from eulen.accounts.models import Language

logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    """The typed codes a refusal carries (§26.3).

    Values are stable API surface. Renaming one is a breaking change to every client
    that branches on it, which is the point of enumerating them here rather than writing
    string literals at raise sites.
    """

    UNAUTHENTICATED = "unauthenticated"
    """No bearer token, or one that did not verify (§5.3)."""

    EMAIL_UNVERIFIED = "email_unverified"
    """§6.2's gate. Distinct from a usage block by decision, not by accident."""

    CAPTCHA_REQUIRED = "captcha_required"
    """§6.3's first rung: a correlation threshold was crossed and the request carried no
    verified Turnstile token."""

    ACCOUNT_RESTRICTED = "account_restricted"
    """§6.3's second rung: the soft block."""

    ACCOUNT_SUSPENDED = "account_suspended"
    ACCOUNT_CLOSED = "account_closed"
    """§5.8: an operator has shut the account out. Only cancelling a plan and deleting the account
    still work."""

    ACCOUNT_DELETED = "account_deleted"
    """§4.6: the account was soft-deleted and is hidden from its own view."""

    CONSENT_REQUIRED = "consent_required"
    """§5.7: the account has not accepted the version of the Terms and the Privacy Policy in
    force, and the request would change something. `details.reason` says whether it accepted none
    or an older one, and `details.version` names the one to show. Accepting it is the remedy."""

    CONSENT_VERSION_OUTDATED = "consent_version_outdated"
    """§5.7: the version being accepted is not the one in force, `details.version`. The person has
    to be shown that one first."""

    RATE_LIMITED = "rate_limited"
    """§6.4's infrastructure control. Carries no message — see `ApiError.message`."""

    NOT_ENTITLED = "not_entitled"
    """§5.3's tier gate: the plan does not include this capability at all.

    **Distinct from `window_exhausted` by decision, not by accident** (§26.3). One is
    fixed by upgrading and the other by waiting, and a client that could not tell them
    apart could not offer the right next step."""

    WINDOW_EXHAUSTED = "window_exhausted"
    """§18.8's hard block, carrying the binding window and the exact reset instant in
    `details`.

    The single sharpest complaint found across the entire competitive research was an
    undisclosed mid-task cliff (`EULEN_COMPETITIVE_LANDSCAPE.md` point 5). This code
    exists so that a limit is never a generic error, and its `details` exist so the
    client can say when, not merely that."""

    TOO_MANY_ACTIONS = "too_many_actions"
    """§18.5's concurrency limit: the student already has the most metered actions running
    at once that one account may. Its remedy is letting one finish — not waiting for a
    window, and not upgrading."""

    COST_CEILING_REACHED = "cost_ceiling_reached"
    """The plan's rolling 31-day ceiling (§32.107). Its remedy is waiting, or credits where they
    can be bought, and `details` carries when it opens again."""

    FREE_ALLOWANCE_EXHAUSTED = "free_allowance_exhausted"
    """Idle's one free session, or its dollar cap, is used (§32.110). Its remedy is upgrading."""

    BILLING_UNAVAILABLE = "billing_unavailable"
    """The payment processor is unconfigured or unreachable (§32.44), or Redis is where a billing
    route cannot do without it. Nothing was charged, and the copy says so."""

    OVERAGE_UNAVAILABLE = "overage_unavailable"
    """This account may not buy overage: a dispute of an earlier purchase was lost (§18.7).
    Its remedy is support, not a retry."""

    NO_BILLING_ACCOUNT = "no_billing_account"
    """A billing-portal request from an account that has never transacted (§19.2)."""

    ALREADY_SUBSCRIBED = "already_subscribed"
    """A checkout started by an account already paying for a live subscription (§19.2).

    **A second subscription is not a plan change.** Stripe's Checkout creates a *new*
    subscription, so a student who checked out again while their current one is live would
    be billed twice and §4.2's one-plan-per-account model would have no row that describes
    them — the duplicate the superseding rule in `accounts.subscriptions` then has to clean
    up after. The refusal points at the billing settings, which is where a change is made and
    where Stripe prorates it.

    `409`, as `no_billing_account`: the request is well-formed and the account's own state
    is what refuses it. Only a live subscription refuses — a paused student resubscribing is
    exactly what this must permit, and an institutional seat holds no Stripe subscription to
    collide with (§19.6)."""

    PROVIDER_UNAVAILABLE = "provider_unavailable"
    """§20.5's honest, retryable provider failure, and §26.3's "provider failure" code.

    **Distinct from saturation, which is not an error.** Load beyond capacity is absorbed
    by queueing (§20.1) and reaches a client as §20.3's `queued` status event on the
    stream, never as a failure — so there is deliberately no error code for it. This code
    means the call was admitted and did not produce an answer.

    Carries `retryable` in `details` because the two facts a client needs are different
    ones: whether to offer "try again" and whether anything was spent. The reservation is
    released before this is raised, so the answer to the second is always no."""

    EMPTY_RESPONSE = "empty_response"
    """The provider completed the call and returned no answer (§9.3).

    **Distinct from `provider_unavailable` by decision, not by accident.** That code says a
    call did not complete, and a client acting on it offers "try again" against an outage
    that is not happening. Here the provider answered, and its answer carried no content and
    no tool call: the turn is failed rather than stored, because an assistant message
    holding `""` renders as an answer that arrived blank — a turn ending with no
    explanation, which `EULEN_COMPETITIVE_LANDSCAPE.md` names as this category's sharpest
    complaint. Nothing is charged, and the student's own message is kept, so §7.3's edit is
    already the retry and no re-paste is needed.

    Reaches a client as the stream's terminal event rather than as an HTTP status, so it
    carries no `details` — it is emitted by `chat/turn.py` after admission, where the
    response has long since begun."""

    OUTPUT_TRUNCATED = "output_truncated"
    """The answer reached the output bound this turn's reasoning setting carries (§18.5).

    **The terminal event of a turn that stopped mid-answer, and not an error in it.** The
    text that arrived is real, complete as far as it goes, and is released to the student
    before this code is emitted — the deltas are not withdrawn. What this says is only that
    the model ran out of room rather than choosing to stop, which is the fact a client
    needs in order to offer "continue" rather than to treat the answer as finished.

    **Distinct from failing the turn.** A truncated answer is charged for what it generated
    (§18.5: a student bears the cost of their own action without exception, and this was
    their dial's choice), so releasing the action would charge nothing for work that was
    delivered. `config/base.py` records the same rule for the cap itself.

    Emitted on the existing `error` event kind, which is terminal, so a client that follows
    the stream stops here exactly as it would on `done` — no new event kind is introduced
    for it."""

    NOT_FOUND = "not_found"
    """A resource that does not exist, or is not this student's (§21.2).

    One code for both, so a prober learns nothing from which one they got — the same
    reasoning §5.3's sign-in refusal and §19.6's activation-key refusal follow."""

    NOT_EDITABLE = "not_editable"
    """§7.3's edit was aimed at something other than the student's own turn."""

    VERSION_CONFLICT = "version_conflict"
    """§16.2's optimistic concurrency: a Writer save carried a version the document has
    moved past, because another device or tab saved first.

    Distinct from `not_editable`, which refuses the wrong *target* and has nothing to do
    with concurrency, and from `not_entitled`: no plan changes it. `409`, for the same
    reason `queue_full` and `turn_already_started` use it — the request is well-formed and
    the resource's current state is what refuses it."""

    READ_ONLY = "read_only"
    """§16.5's `reader` tried to post in a shared thread they can read.

    Distinct from `not_entitled`, whose remedy is a plan: what limits a reader is the role
    they were invited at, and a client that could not tell the two apart would offer an
    upgrade that changes nothing."""

    QUEUE_FULL = "queue_full"
    """§7.9: a thread's queue holds all the waiting messages it may, overall or from this
    participant. Distinct from `window_exhausted`: nothing is spent, and the remedy is the
    queue moving, not a window refilling."""

    STEER_NOT_PERMITTED = "steer_not_permitted"
    """§7.9: Stop or Steer aimed at another participant's running turn in a group whose
    owner has not allowed it. Distinct from `not_entitled`: no plan changes it."""

    STUDY_GROUP_FULL = "study_group_full"
    """§16.5: the group has every seat it may — members plus invites still open — and the
    owner asked for another invite. Distinct from `not_entitled`: no plan changes it."""

    STUDY_GROUP_LIMIT = "study_group_limit"
    """§16.5: the account owns as many live groups as one account may and asked to create
    another. Distinct from `not_entitled`: the plan includes groups, the count is the limit."""

    ALREADY_MEMBER = "already_member"
    """§16.5: an invite redeemed by a student already in its group, carrying `group_id` in
    `details` — the caller is a member, so the group is theirs to know, and a client takes them
    to it. Nothing is redeemed: the invite stays open for whoever it was meant for.

    **Distinct from `not_found` by decision.** Every way a token can be *wrong* is still one
    `not_found` (§21.2); this one is a token that would have worked, held by someone it cannot
    admit, and telling a member "this invite is not valid" sends them hunting for a new one."""

    TURN_ALREADY_STARTED = "turn_already_started"
    """§7.9: an edit or a withdrawal of a queued message that is no longer waiting — it
    has begun, or it was already withdrawn or refused. Named for the common case."""

    ANSWER_IN_PROGRESS = "answer_in_progress"
    """§7.4: a student's message cannot be deleted while an answer to it is still being written
    or waits in the queue — deleting it hides its answers with it (founder decision,
    2026-12-07), and an answer still arriving would land in an exchange already gone.

    Distinct from `turn_already_started`, which is about changing a queued message, and from
    `not_editable`, which refuses the wrong target: this one clears by itself when the answer
    ends, or at once when it is stopped. `409`, for `queue_full`'s reason."""

    NOT_AN_ANSWER = "not_an_answer"
    """§7.10: feedback was sent for a student's message rather than an answer. Only Eulen's
    answers are rated. A client mistake rather than a refusal of the student — a client offers
    rating on answers alone — so, like `invalid_scope`, it carries no copy. `422`."""

    ANSWER_NOT_FINISHED = "answer_not_finished"
    """§7.10: feedback was sent for an answer still being written or waiting its turn. It clears
    by itself when the answer ends, or at once when it is stopped — a stopped answer may be
    rated. Distinct from `answer_in_progress`, which refuses a delete and is worded for one. No
    copy: a client offers rating only once an answer has ended. `409`, for `queue_full`'s
    reason."""

    NOT_GROUP_OWNER = "not_group_owner"
    """§16.5's owner-only permissions — inviting, removing another member, deleting the
    group, reading its reports — asked for by a member who is not the owner.

    Distinct from `not_entitled` for `read_only`'s reason: ownership is not a plan feature,
    so the plan copy would be untrue."""

    CONTEXT_TOO_LARGE = "context_too_large"
    """§8.4 priority 1: region A plus the current turn will not fit.

    **The explicit failure the architecture requires** rather than a silently truncated
    safety layer. Distinct from `window_exhausted` by decision: waiting does not help and
    neither does upgrading — the message itself is what has to change."""

    ACTIVATION_KEY_INVALID = "activation_key_invalid"
    """§19.6's redeem refusal. One code for unknown, already-redeemed and lapsed, so a
    prober learns nothing from which one they got (§21.2)."""

    SEAT_ALREADY_HELD = "seat_already_held"
    """A redemption attempted by an account already on an institutional seat (§19.6).

    **Distinct from `activation_key_invalid`, and that distinction is the point.** The key
    is valid and unspent; what refuses it is the account's own state. Reporting this as an
    invalid key would tell a student holding a perfectly good key that it is broken, which
    is both untrue and unactionable.

    Distinct from `already_subscribed` for the mirror reason: a card subscription is
    changed in billing settings, and a seat is not something a student can give back from
    any screen. `409`, for `already_subscribed`'s reason — the request is understood and
    the account's current state refuses it."""

    ATTACHMENT_REJECTED = "attachment_rejected"
    """§7.6's upload refusal: this deployment does not process that type.

    One code for "no accepted type carries that MIME", "the bytes are not the declared type",
    and "no engine here serves that route", because all three have the same remedy — a
    different file — and separating them would only inform somebody probing the boundary
    (§21.2). **Distinct from `attachment_too_large`**, which is the same file at a different
    size and has a different remedy."""

    STORAGE_FULL = "storage_full"
    """The account's uploads would exceed its storage allowance, carrying `allowance_bytes`
    and `stored_bytes` in `details`. The same allowance on every tier, so never an upgrade
    prompt (`eulen.accounts.storage`)."""

    ATTACHMENT_TOO_LARGE = "attachment_too_large"
    """§7.6's per-file cap, carrying `max_bytes` in `details`.

    Per file only: there is no per-conversation aggregate and no tier multiplier **[DECIDED —
    founder, 2026-08-21]**, so this never means "you have uploaded too much" and never becomes
    an upgrade prompt. Caps are published by `GET /v1/capabilities/attachments`, so a client
    that read it cannot produce this."""

    PICTURE_REJECTED = "picture_rejected"
    """§16.6's upload refusal: the bytes are not a JPEG, PNG or WebP image that decodes. One code
    for every reason, for `attachment_rejected`'s: the remedy is the same different file."""

    PICTURE_TOO_LARGE = "picture_too_large"
    """§16.6: the picture has more bytes than `max_bytes` in `details`, or more pixels than Eulen
    decodes. Never an upgrade prompt: the limit is the same for everyone."""

    PICTURE_TOO_SMALL = "picture_too_small"
    """§16.6: the picture's shorter side is under `min_side` in `details`."""

    PICTURES_UNAVAILABLE = "pictures_unavailable"
    """§16.6: picture storage is not reachable or not configured. Retryable; nothing changed."""

    PICTURE_SUSPENDED = "picture_suspended"
    """§16.6: an operator has suspended this account's ability to set a picture. Not retryable;
    nothing changed."""

    MEMORY_FULL = "memory_full"
    """A fact the student wrote, refused at the per-user memory ceiling (§11.5, §32.77).

    Carries `limit` and `stored` in `details`. Distinct from `storage_full`, which is bytes
    of uploads, and from `window_exhausted`: nothing resets on its own, and the remedy is the
    student's — delete a fact, which the panel lists whether or not Eulen is using it. The
    same ceiling on every tier, so never an upgrade prompt."""

    CONFIRMATION_REQUIRED = "confirmation_required"
    """§12.2's server-enforced Deep Research precondition: the request did not carry
    `confirmed: true`. A client bug must not spend a student's quota silently."""

    DEEP_RESEARCH_ALLOWANCE_EXHAUSTED = "deep_research_allowance_exhausted"
    """Plus's own "limited" Deep Research allowance (§12.4), distinct from
    `window_exhausted`: the general credit pool is a different ceiling with a
    different remedy."""

    INVALID_SCOPE = "invalid_scope"
    """§10.6's per-turn scope names a kind that addresses objects and named none, or names
    `course_context` and named some.

    A client mistake rather than a refusal of the student: both cases mean the parameter
    was misunderstood, and silently reinterpreting either would leave a student believing
    they had narrowed a turn to something. Distinct from `not_found` on purpose — the ids
    are not being looked up here, the *shape* of the request is wrong, and a `404` would
    send a client hunting for a missing object that may well exist."""

    UNKNOWN_SKILL = "unknown_skill"
    """A request named a skill Eulen's library does not have (§15.6). `details.skills` echoes the
    names it did not know. A client mistake rather than a refusal of the student — the library a
    client offers is `GET /v1/skills` — so, like `invalid_scope`, it carries no copy."""

    SKILL_CONFLICT = "skill_conflict"
    """A request named two skills of one category, of which only one may be active (§15.6).
    `details.category` names the category and `details.skills` the two that collided. Refused
    rather than resolved by picking one: a client that let a student choose both has to be told,
    and an answer in a style the student did not end up meaning is worse than a refusal."""

    KIT_KEY_INVALID = "kit_key_invalid"
    """§5.9: a Kit request carried no key, or one Eulen does not know or its owner ended. One code
    for all of them, so a prober learns nothing from which one they got (§21.2)."""

    KIT_KEY_EXPIRED = "kit_key_expired"
    """§5.9: the key's own end date has passed. Its remedy is a new date or a new key."""

    KIT_KEY_PAUSED = "kit_key_paused"
    """§5.9: the key is sound and its account's plan does not include the Eulen Kit now. Distinct
    from `not_entitled`, which refuses one experience of a plan that includes the Kit."""

    KIT_KEY_LIMIT = "kit_key_limit"
    """§5.9: the account holds as many working keys as one account may, `details.limit`. Its remedy
    is ending one, never an upgrade."""

    PASSAGE_NOT_IN_FILE = "passage_not_in_file"
    """A passage a student asked to save from their own file is not in that file's text on the
    page they named or a page beside it (§16.1, `workspace.library.save_passage`). Nothing was
    saved. `422`: the file is theirs and the request is well formed, but what it asks the
    Library to keep is not what the file says, and a saved passage is only ever words the file
    really holds."""

    SCOPE_UNAVAILABLE = "scope_unavailable"
    """§10.6's scope names Library items or attachments this student cannot use: they do not
    exist, were deleted, are not theirs, or are not cleared for use. **One code for every
    reason**, so the answer cannot be used to learn which identifiers belong to someone else.
    `details.ids` is only what the client sent. An edit or a regeneration carries its original's
    scope and is refused the same way when it no longer can be used."""

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        """An open string in the API description, naming today's codes. Codes are added, and a
        client generated from a closed list could not read a refusal newer than itself."""
        schema = handler(core_schema)
        described = handler.resolve_ref_schema(schema)
        del described["enum"]
        described["description"] = (
            "Stable code to branch on. New ones may be added, so handle one you do not know. "
            f"Known today: {', '.join(cls)}"
        )
        return schema


class ErrorBody(BaseModel):
    """The `error` object every failure carries."""

    model_config = ConfigDict(frozen=True)

    code: ErrorCode
    message: str | None
    """Authored copy in the caller's language, or `null` where there is deliberately
    none — §6.4 specifies a **bare** `429`, because a limit a real student cannot reach
    has nothing honest to say to the student who somehow did."""

    details: dict[str, JsonValue] | None = None
    """Machine-readable facts about this refusal, or `null` where there are none.

    §18.8 requires a hard block to carry "the window that bound, the reset instant, and
    whether overage is available", and none of those three is copy: a client branches on
    them, renders the instant in the device's own timezone, and shows the overage option
    only where it exists. Putting them here rather than inside `message` is what stops a
    client parsing prose to find them — the failure mode §26.3's split between a stable
    `code` and an authored `message` exists to prevent, arriving one layer down.
    """


class ErrorResponse(BaseModel):
    """The response body of every typed failure."""

    model_config = ConfigDict(frozen=True)

    error: ErrorBody


class ApiError(Exception):
    """A failure with a typed code and, usually, authored bilingual copy.

    Raised anywhere in the request path and rendered by `handle_api_error` below, so a
    raise site never builds a response and cannot get the envelope subtly wrong.
    """

    def __init__(
        self,
        code: ErrorCode,
        status_code: int,
        *,
        copy: LocalisedText | None = None,
        headers: dict[str, str] | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.copy = copy
        self.headers = headers
        self.details = details
        super().__init__(code.value)

    def render(self, language: Language) -> ErrorResponse:
        """The response body, with the message resolved to `language`."""
        return ErrorResponse(
            error=ErrorBody(
                code=self.code,
                message=self.copy.resolve(language) if self.copy is not None else None,
                details=self.details,
            )
        )


REQUEST_LANGUAGE_ATTRIBUTE: Final = "eulen_language"
"""Where the authorization dependency parks the resolved language on the request.

The error handler runs after the dependency has been unwound, so it cannot re-resolve
`users.preferred_language` itself — the account may not even exist. Stashing the
language as soon as it is known means an error raised deep in a handler is still
rendered in the student's own language rather than falling back to English (§22.1).
"""


async def handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    """Render an `ApiError` in the caller's language.

    The signature is Starlette's — `Exception` rather than `ApiError` — because that is
    what `add_exception_handler` types its callbacks as. The narrowing below is
    therefore a real check, not a formality.

    Language resolution has two sources and prefers the account's own: the dependency
    stashes `users.preferred_language` the moment the user is resolved, and
    `Accept-Language` covers everything before that point.

    **The response names the language it used** (`Content-Language`) whenever it carries a
    message, because the two sources can disagree with the client's interface: an Arabic
    account on an English device reads its refusals in Arabic. A refusal with no message
    (`copy` is `None`) carries no text in any language and names none.
    """
    if not isinstance(exc, ApiError):  # pragma: no cover — registered for ApiError only
        raise exc

    language = getattr(request.state, REQUEST_LANGUAGE_ATTRIBUTE, None)
    if not isinstance(language, Language):
        language = language_from_accept(request.headers.get("accept-language"))

    logger.info(
        "Request refused",
        extra={"error_code": exc.code.value, "http_status": exc.status_code},
    )
    response = JSONResponse(
        status_code=exc.status_code,
        content=exc.render(language).model_dump(mode="json"),
        headers=exc.headers,
    )
    if exc.copy is not None:
        content_language.mark(response.headers, [language])
    return response


UNAUTHENTICATED_HEADERS: Final[dict[str, str]] = {"WWW-Authenticate": "Bearer"}
"""RFC 6750's challenge header on a `401`.

Included because a `401` without one is not a well-formed challenge, and omitting it is
the sort of detail that makes a client's generic HTTP layer retry rather than
re-authenticate. It names the scheme and nothing else — no realm, which would be an
internal name on an unauthenticated response.
"""


def unauthenticated() -> ApiError:
    """§5.3's deny-by-default rejection."""
    return ApiError(
        ErrorCode.UNAUTHENTICATED,
        status.HTTP_401_UNAUTHORIZED,
        copy=UNAUTHENTICATED,
        headers=UNAUTHENTICATED_HEADERS,
    )


def kit_key_invalid() -> ApiError:
    """§5.9: no key, an unknown one or an ended one."""
    return ApiError(
        ErrorCode.KIT_KEY_INVALID,
        status.HTTP_401_UNAUTHORIZED,
        copy=KIT_KEY_INVALID,
        headers=dict(UNAUTHENTICATED_HEADERS),
    )


def kit_key_expired() -> ApiError:
    """§5.9: the key's end date has passed."""
    return ApiError(
        ErrorCode.KIT_KEY_EXPIRED,
        status.HTTP_401_UNAUTHORIZED,
        copy=KIT_KEY_EXPIRED,
        headers=dict(UNAUTHENTICATED_HEADERS),
    )


def kit_key_paused() -> ApiError:
    """§5.9: the plan in force does not include the Kit."""
    return ApiError(ErrorCode.KIT_KEY_PAUSED, status.HTTP_403_FORBIDDEN, copy=KIT_KEY_PAUSED)


def kit_key_limit(limit: int) -> ApiError:
    """§5.9: as many working keys as one account may have. `409`, for `queue_full`'s reason."""
    return ApiError(
        ErrorCode.KIT_KEY_LIMIT,
        status.HTTP_409_CONFLICT,
        copy=KIT_KEY_LIMIT,
        details={"limit": limit},
    )


def email_unverified() -> ApiError:
    """§6.2's hard entitlement block on credit consumption.

    `403` rather than `402` or `429`: the account is authenticated and the request is
    understood, and what is missing is a step the student can complete — which is
    exactly what "forbidden, and here is why" is for. It must not share a status code
    with a usage block for the same reason it must not share copy.
    """
    return ApiError(
        ErrorCode.EMAIL_UNVERIFIED,
        status.HTTP_403_FORBIDDEN,
        copy=EMAIL_UNVERIFIED,
    )


def captcha_required() -> ApiError:
    """§6.3's first rung."""
    return ApiError(
        ErrorCode.CAPTCHA_REQUIRED,
        status.HTTP_403_FORBIDDEN,
        copy=CAPTCHA_REQUIRED,
    )


def account_restricted() -> ApiError:
    """§6.3's second rung, the soft block."""
    return ApiError(
        ErrorCode.ACCOUNT_RESTRICTED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_RESTRICTED,
    )


def account_suspended() -> ApiError:
    """§5.8: an operator has suspended the account."""
    return ApiError(
        ErrorCode.ACCOUNT_SUSPENDED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_SUSPENDED,
    )


def account_closed() -> ApiError:
    """§5.8: an operator has closed the account."""
    return ApiError(
        ErrorCode.ACCOUNT_CLOSED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_CLOSED,
    )


def account_deleted() -> ApiError:
    """§4.6: a request carrying a soft-deleted account's token."""
    return ApiError(
        ErrorCode.ACCOUNT_DELETED,
        status.HTTP_403_FORBIDDEN,
        copy=ACCOUNT_DELETED,
    )


def consent_required(reason: str, version: date) -> ApiError:
    """§5.7: a request that would change something, before the texts in force are accepted."""
    return ApiError(
        ErrorCode.CONSENT_REQUIRED,
        status.HTTP_403_FORBIDDEN,
        copy=CONSENT_REQUIRED,
        details={"reason": reason, "version": version.isoformat()},
    )


def consent_version_outdated(version: date) -> ApiError:
    """§5.7: an acceptance of a version other than `version`, the one in force."""
    return ApiError(
        ErrorCode.CONSENT_VERSION_OUTDATED,
        status.HTTP_409_CONFLICT,
        copy=CONSENT_VERSION_OUTDATED,
        details={"version": version.isoformat()},
    )


def rate_limited(retry_after_seconds: float | None = None) -> ApiError:
    """§6.4's bare `429`, carrying `Retry-After` where the window's life is known.

    **No copy, by decision.** Rate limiting is an infrastructure control and is never
    conflated with credit metering, which has honest user-visible exhaustion copy naming
    the binding window and its reset instant (§18.8). A message here would be the first
    step toward a student reading an infrastructure hiccup as a billing wall.

    **A header is not copy.** `Retry-After` is the standard way a `429` says when to come back,
    and without it a client's only honest option is to guess — which is a tight retry loop, the
    thing a limiter exists to prevent. It is emitted only where the caller knows the remaining
    window (both limiters do), and only as a whole number of seconds, which is what the header's
    delta form requires; a sub-second remainder is reported as `1`, never `0`.
    """
    headers: dict[str, str] | None = None
    if retry_after_seconds is not None:
        headers = {"Retry-After": str(max(1, math.ceil(retry_after_seconds)))}
    return ApiError(
        ErrorCode.RATE_LIMITED,
        status.HTTP_429_TOO_MANY_REQUESTS,
        headers=headers,
    )


def not_entitled() -> ApiError:
    """§5.3's tier gate.

    `403` rather than `402 Payment Required`: the request is understood and refused on
    authorization grounds, and `402` would frame every locked capability as a bill
    waiting to be paid — which is both wrong for an institutional seat holder and the
    pushy version of §19.4's "never a manufactured upgrade prompt".
    """
    return ApiError(
        ErrorCode.NOT_ENTITLED,
        status.HTTP_403_FORBIDDEN,
        copy=NOT_ENTITLED,
    )


def window_exhausted(
    *,
    pool: str,
    binding_window: str,
    reset_at: datetime | None,
    overage_available: bool,
    remaining_5h: str,
    remaining_5d: str,
) -> ApiError:
    """§18.8's hard block: distinct, honest, and carrying everything it must.

    `429` because this is a rate outcome rather than an authorization one, and
    deliberately the same status as §6.4's infrastructure limiter but never the same
    *code* — the two are told apart by `code`, which is what a client branches on, and
    they carry entirely different bodies: this one has honest copy and typed details,
    that one has neither by decision.

    The copy varies on two axes and both matter. **Which pool** ran out, because a
    student out of web search is not out of messages (§18.2). **Whether overage exists**,
    because offering a remedy a deployment cannot sell is as dishonest as hiding one it
    can (§18.7).
    """
    if pool == "web_search":
        message = (
            WINDOW_EXHAUSTED_WEB_SEARCH_WITH_OVERAGE
            if overage_available
            else WINDOW_EXHAUSTED_WEB_SEARCH
        )
    else:
        message = (
            WINDOW_EXHAUSTED_GENERAL_WITH_OVERAGE if overage_available else WINDOW_EXHAUSTED_GENERAL
        )
    return ApiError(
        ErrorCode.WINDOW_EXHAUSTED,
        status.HTTP_429_TOO_MANY_REQUESTS,
        copy=message,
        details={
            "pool": pool,
            "binding_window": binding_window,
            # ISO-8601 with an offset, never a local time or a bare wall clock. The
            # client renders it in the device's timezone — a deliberate split (§10.4,
            # `accounts/copy.py`), not a gap: `users.timezone` is stored (§14.2) but the
            # device zone is what a per-device instant should render in.
            "reset_at": reset_at.isoformat() if reset_at is not None else None,
            "overage_available": overage_available,
            "remaining_5h": remaining_5h,
            "remaining_5d": remaining_5d,
        },
    )


def too_many_actions() -> ApiError:
    """§18.5's concurrency limit. `429`: retrying once a running action finishes succeeds,
    and nothing about the plan or the budget refused it."""
    return ApiError(
        ErrorCode.TOO_MANY_ACTIONS, status.HTTP_429_TOO_MANY_REQUESTS, copy=TOO_MANY_ACTIONS
    )


def cost_ceiling_reached(
    *,
    reset_at: datetime | None,
    overage_available: bool = False,
) -> ApiError:
    """The rolling 31-day cost ceiling (§32.107). `429`: it lifts by itself, and says when.

    Purchased credits still pay past it, so it says what a window's block says about them
    (§18.7): whether more can be bought. `reset_at` is `null` when the room is taken by the
    student's own running work, which frees it when that work ends. A call refused mid-action
    (`CostCeilingReachedError`) has no admission to read these from, and reports only the
    code.
    """
    return ApiError(
        ErrorCode.COST_CEILING_REACHED,
        status.HTTP_429_TOO_MANY_REQUESTS,
        copy=COST_CEILING_REACHED_WITH_OVERAGE if overage_available else COST_CEILING_REACHED,
        details={
            "reset_at": None if reset_at is None else reset_at.isoformat(),
            "overage_available": overage_available,
        },
    )


def free_allowance_exhausted() -> ApiError:
    """Idle's one free session used, or its dollar cap reached (§32.110). `403`: only upgrading
    helps."""
    return ApiError(
        ErrorCode.FREE_ALLOWANCE_EXHAUSTED,
        status.HTTP_403_FORBIDDEN,
        copy=FREE_ALLOWANCE_EXHAUSTED,
    )


def confirmation_required() -> ApiError:
    """§12.2's precondition: a Deep Research request with no `confirmed: true`.

    `400` rather than `403` or `409`: the request is understood and nothing about the
    student's account is in question — it is simply missing a field, and resubmitting
    with it set is the entire remedy.
    """
    return ApiError(
        ErrorCode.CONFIRMATION_REQUIRED,
        status.HTTP_400_BAD_REQUEST,
        copy=CONFIRMATION_REQUIRED,
    )


def deep_research_allowance_exhausted() -> ApiError:
    """Plus's own rolling run-count cap (§12.4, §18.9)."""
    return ApiError(
        ErrorCode.DEEP_RESEARCH_ALLOWANCE_EXHAUSTED,
        status.HTTP_429_TOO_MANY_REQUESTS,
        copy=DEEP_RESEARCH_ALLOWANCE_EXHAUSTED,
    )


def provider_unavailable() -> ApiError:
    """§20.5's provider failure, after the reservation has been released.

    `503` rather than `500`: nothing is wrong with the request, and the honest shape of
    "this did not work, try again" is a service-unavailable. A `500` would additionally
    be a claim about *where* the fault is that this backend cannot make — the call may
    have timed out, been refused, or answered in a shape the wire contract rejects.

    It discloses none of that (§21.2, §26.3). What reaches the client is that the turn
    failed, that retrying is reasonable, and that nothing was charged.
    """
    return ApiError(
        ErrorCode.PROVIDER_UNAVAILABLE,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        copy=PROVIDER_UNAVAILABLE,
        details={"retryable": True},
    )


def not_found() -> ApiError:
    """A resource that is not this student's, or does not exist (§21.2).

    `404` for both. A `403` would confirm the resource exists, which is precisely what a
    caller enumerating ids is trying to learn.
    """
    return ApiError(ErrorCode.NOT_FOUND, status.HTTP_404_NOT_FOUND, copy=NOT_FOUND)


def not_editable() -> ApiError:
    """§7.3's edit aimed at something other than a student's own turn."""
    return ApiError(ErrorCode.NOT_EDITABLE, status.HTTP_409_CONFLICT, copy=NOT_EDITABLE)


def version_conflict() -> ApiError:
    """§16.2's optimistic concurrency: the save's version is behind the document's.

    `409` rather than `400` or `412`: the request is well-formed and current, and the
    document's own state is what refuses it — precisely the status a client's generic HTTP
    layer treats as "rebase and retry" rather than as a bug. Nothing was written, so the
    copy's remedy (reload, then save again) loses none of the student's edit.
    """
    return ApiError(ErrorCode.VERSION_CONFLICT, status.HTTP_409_CONFLICT, copy=VERSION_CONFLICT)


def read_only() -> ApiError:
    """§16.5's reader, posting where they may only read.

    `403`: the thread is visible to them, so a `404` would be a lie about something they
    are looking at, and the request is refused on authorization grounds.
    """
    return ApiError(ErrorCode.READ_ONLY, status.HTTP_403_FORBIDDEN, copy=READ_ONLY)


def not_group_owner() -> ApiError:
    """§16.5's owner-only permission, asked for by another member of the group.

    `403`, and only ever to a member: someone outside the group is told the group does not
    exist (`not_found`), because confirming it does is what an outsider probing ids wants.
    """
    return ApiError(ErrorCode.NOT_GROUP_OWNER, status.HTTP_403_FORBIDDEN, copy=NOT_GROUP_OWNER)


def queue_full() -> ApiError:
    """§7.9's queue caps. `409`: the thread's state refuses it, not the student's plan."""
    return ApiError(ErrorCode.QUEUE_FULL, status.HTTP_409_CONFLICT, copy=QUEUE_FULL)


def steer_not_permitted() -> ApiError:
    """§7.9: another participant's turn, which this group does not let others interrupt."""
    return ApiError(
        ErrorCode.STEER_NOT_PERMITTED, status.HTTP_403_FORBIDDEN, copy=STEER_NOT_PERMITTED
    )


def study_group_full() -> ApiError:
    """§16.5's group size. `409`: the group's state refuses it, not the student's plan."""
    return ApiError(ErrorCode.STUDY_GROUP_FULL, status.HTTP_409_CONFLICT, copy=STUDY_GROUP_FULL)


def study_group_limit() -> ApiError:
    """§16.5's cap on the groups one account owns. `409`, for `study_group_full`'s reason."""
    return ApiError(ErrorCode.STUDY_GROUP_LIMIT, status.HTTP_409_CONFLICT, copy=STUDY_GROUP_LIMIT)


def already_member(group_id: uuid.UUID) -> ApiError:
    """§16.5: the student redeeming an invite is already in its group. `409`, for
    `study_group_full`'s reason, with the group named so a client can take them to it."""
    return ApiError(
        ErrorCode.ALREADY_MEMBER,
        status.HTTP_409_CONFLICT,
        copy=ALREADY_MEMBER,
        details={"group_id": str(group_id)},
    )


def turn_already_started() -> ApiError:
    """§7.9: the queued message is no longer waiting, so it is no longer the author's to
    change."""
    return ApiError(
        ErrorCode.TURN_ALREADY_STARTED, status.HTTP_409_CONFLICT, copy=TURN_ALREADY_STARTED
    )


def answer_in_progress() -> ApiError:
    """§7.4: an answer to this message is still being written or waiting its turn."""
    return ApiError(ErrorCode.ANSWER_IN_PROGRESS, status.HTTP_409_CONFLICT, copy=ANSWER_IN_PROGRESS)


def not_an_answer() -> ApiError:
    """§7.10: only an answer may be rated (`ErrorCode.NOT_AN_ANSWER`)."""
    return ApiError(ErrorCode.NOT_AN_ANSWER, status.HTTP_422_UNPROCESSABLE_CONTENT)


def answer_not_finished() -> ApiError:
    """§7.10: the answer is still being written or waits its turn
    (`ErrorCode.ANSWER_NOT_FINISHED`)."""
    return ApiError(ErrorCode.ANSWER_NOT_FINISHED, status.HTTP_409_CONFLICT)


def invalid_scope(reason: str, *, code: str | None = None) -> ApiError:
    """§10.6's scope was well-typed and internally inconsistent.

    `422` rather than `400`, matching FastAPI's own validation status for a body whose
    values do not cohere — a client that gets one from its own schema layer and one from
    here should not have to tell them apart.

    **`reason` goes in `details`, never in `message`.** §26.3 splits a stable machine code
    from authored, bilingual copy (§22.1), and this reason is neither: it is a developer's
    explanation of a request shape, so it belongs where a client reads facts rather than
    where a student reads prose. The `message` stays `None` for the same reason §6.4's
    bare `429` does — there is no honest thing to say to a *student* about a request their
    client built wrongly.

    **`code`, where a refusal has one, is what a client words** (frontend-driven enhancement,
    2026-12-09). A standing task's refusal is the student's own choice failing a stated rule —
    a deadline closer than its lead, a schedule denser than the floor — which a student does
    need to hear, in their language. `details.code` is the stable value a client localises from
    (`agent.tasks.TaskRefusal`); `reason` stays beside it, in English, for a developer, so no
    client ever has to parse prose.
    """
    details: dict[str, JsonValue] = {"reason": reason}
    if code is not None:
        details["code"] = code
    return ApiError(
        ErrorCode.INVALID_SCOPE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        details=details,
    )


def passage_not_in_file() -> ApiError:
    """§16.1: the text a student selected could not be found in their file's own text, so it
    was not saved (`ErrorCode.PASSAGE_NOT_IN_FILE`). `422`, with copy: the student hears it."""
    return ApiError(
        ErrorCode.PASSAGE_NOT_IN_FILE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        copy=PASSAGE_NOT_IN_FILE,
    )


def unknown_skill(skills: Sequence[str]) -> ApiError:
    """A request named skills the library does not have (`ErrorCode.UNKNOWN_SKILL`). `422`, as
    `invalid_scope`, with the client's own values echoed."""
    return ApiError(
        ErrorCode.UNKNOWN_SKILL,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        details={"skills": list(skills)},
    )


def skill_conflict(category: str, skills: Sequence[str]) -> ApiError:
    """A request named two skills of one category (`ErrorCode.SKILL_CONFLICT`). `422`."""
    return ApiError(
        ErrorCode.SKILL_CONFLICT,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        details={"category": category, "skills": list(skills)},
    )


def scope_unavailable(ids: Sequence[uuid.UUID]) -> ApiError:
    """A turn's scope names items the student cannot use (`ErrorCode.SCOPE_UNAVAILABLE`).

    `422`, as `invalid_scope`: the scope is the part of the request that cannot be honoured.
    `ids` are the client's own values, echoed so it can drop them and send the rest; nothing
    about why each is unavailable is said.
    """
    return ApiError(
        ErrorCode.SCOPE_UNAVAILABLE,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        details={"ids": [str(identifier) for identifier in ids]},
    )


def attachment_rejected() -> ApiError:
    """§7.6's refusal for a type this deployment cannot process.

    `400` rather than `415`: the *request* is malformed against a contract the client was
    served, not a media type the endpoint itself declines to accept — the body is JSON either
    way, and the file it describes has not been sent yet.
    """
    return ApiError(
        ErrorCode.ATTACHMENT_REJECTED,
        status.HTTP_400_BAD_REQUEST,
        copy=ATTACHMENT_REJECTED,
    )


def attachment_too_large(max_bytes: int) -> ApiError:
    """§7.6's per-file cap, with the cap in `details`.

    `413`, matching `context_too_large`: the request is well-formed and its declared *size* is
    the problem, which is the one thing that status says precisely. Nothing was stored and
    nothing was charged — the reservation is taken after this check, not before it.

    The number is machine-readable rather than inside the copy, for the reason §18.8's block
    puts its reset instant in `details`: a client renders it, and prose a client has to parse
    is the failure §26.3's split between `code` and `message` exists to prevent.
    """
    return ApiError(
        ErrorCode.ATTACHMENT_TOO_LARGE,
        status.HTTP_413_CONTENT_TOO_LARGE,
        copy=ATTACHMENT_TOO_LARGE,
        details={"max_bytes": max_bytes},
    )


def picture_rejected() -> ApiError:
    """§16.6's refusal of bytes that are not a picture Eulen takes. `415`: the body *is* the file
    here, unlike an attachment's declaration, and its media type is what is refused."""
    return ApiError(
        ErrorCode.PICTURE_REJECTED,
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        copy=PICTURE_REJECTED,
    )


def picture_too_large(max_bytes: int) -> ApiError:
    """§16.6's byte or pixel limit, with the byte limit in `details`. `413`, as
    `attachment_too_large`. Nothing was stored."""
    return ApiError(
        ErrorCode.PICTURE_TOO_LARGE,
        status.HTTP_413_CONTENT_TOO_LARGE,
        copy=PICTURE_TOO_LARGE,
        details={"max_bytes": max_bytes},
    )


def picture_too_small(min_side: int) -> ApiError:
    """§16.6's smallest side, in `details`. `422`: a well-formed picture the content of which
    cannot be used."""
    return ApiError(
        ErrorCode.PICTURE_TOO_SMALL,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        copy=PICTURE_TOO_SMALL,
        details={"min_side": min_side},
    )


def picture_suspended() -> ApiError:
    """§16.6: the account may not set a picture while an operator's suspension stands. `403`:
    the request was understood and is refused for this account, and trying again changes
    nothing."""
    return ApiError(
        ErrorCode.PICTURE_SUSPENDED,
        status.HTTP_403_FORBIDDEN,
        copy=PICTURE_SUSPENDED,
    )


def pictures_unavailable() -> ApiError:
    """§16.6: picture storage is not configured or did not answer. `503`, retryable, as
    `provider_unavailable`; nothing was changed."""
    return ApiError(
        ErrorCode.PICTURES_UNAVAILABLE,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        copy=PICTURES_UNAVAILABLE,
        details={"retryable": True},
    )


def storage_full(*, allowance_bytes: int, stored_bytes: int) -> ApiError:
    """An upload that would take the account past its storage allowance.

    `413`, like `attachment_too_large`: the request is well-formed and its size is the
    problem. Refused before the upload is admitted, so nothing was stored and nothing charged."""
    return ApiError(
        ErrorCode.STORAGE_FULL,
        status.HTTP_413_CONTENT_TOO_LARGE,
        copy=STORAGE_FULL,
        details={"allowance_bytes": allowance_bytes, "stored_bytes": stored_bytes},
    )


def memory_full(*, limit: int, stored: int) -> ApiError:
    """A fact the student wrote, refused because they already hold `limit` of them.

    `409`: the request is well-formed and the store's state refuses it, like `queue_full`.
    Nothing was written, and nothing else was given up to make room — the copy's remedy is
    the student's to take."""
    return ApiError(
        ErrorCode.MEMORY_FULL,
        status.HTTP_409_CONFLICT,
        copy=MEMORY_FULL,
        details={"limit": limit, "stored": stored},
    )


def context_too_large() -> ApiError:
    """§8.4's refusal when region A plus the current turn will not fit.

    `413` rather than `400`: the request is well-formed and its *size* is the problem,
    which is the one thing that status code says precisely. Nothing was charged — the
    refusal happens during assembly, before admission and before any provider call.
    """
    return ApiError(
        ErrorCode.CONTEXT_TOO_LARGE,
        status.HTTP_413_CONTENT_TOO_LARGE,
        copy=CONTEXT_TOO_LARGE,
    )


def billing_unavailable() -> ApiError:
    """The processor is unconfigured or unreachable (§32.44).

    `503` rather than `500`: nothing is broken about the request, and the honest shape
    of "try again shortly" is a service-unavailable, not an internal error.
    """
    return ApiError(
        ErrorCode.BILLING_UNAVAILABLE,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        copy=BILLING_UNAVAILABLE,
    )


def overage_unavailable() -> ApiError:
    """An overage purchase refused because a lost dispute blocked this account (§18.7).
    `403`: the request is understood, and this account is not permitted it."""
    return ApiError(
        ErrorCode.OVERAGE_UNAVAILABLE,
        status.HTTP_403_FORBIDDEN,
        copy=OVERAGE_UNAVAILABLE,
    )


def no_billing_account() -> ApiError:
    """A portal request from an account with no Stripe customer (§19.2)."""
    return ApiError(
        ErrorCode.NO_BILLING_ACCOUNT,
        status.HTTP_409_CONFLICT,
        copy=NO_BILLING_ACCOUNT,
    )


def already_subscribed() -> ApiError:
    """A checkout from an account whose subscription is already live (§19.2).

    `409` for `no_billing_account`'s reason: the request is understood and it is the
    account's current state that refuses it. Nothing was charged — the refusal happens
    before Stripe is called, so there is no session and no second subscription.
    """
    return ApiError(
        ErrorCode.ALREADY_SUBSCRIBED,
        status.HTTP_409_CONFLICT,
        copy=ALREADY_SUBSCRIBED,
    )


def subscription_blocks_redemption() -> ApiError:
    """A redemption from an account already paying for a card subscription (§19.6).

    **The same code as a refused checkout and not the same copy**, because the two are the
    same *state* and different *remedies*: a client branches on the state, and only the
    sentence a student reads changes. What they need to hear here is that the key they are
    holding was not consumed — the refusal happens before the seat is claimed — because
    "already subscribed" alone reads as though the key was spent.
    """
    return ApiError(
        ErrorCode.ALREADY_SUBSCRIBED,
        status.HTTP_409_CONFLICT,
        copy=ALREADY_SUBSCRIBED_REDEEM,
    )


def seat_already_held() -> ApiError:
    """A redemption from an account already covered by an institutional seat (§19.6).

    `409` rather than `400`: the key is not what is wrong — the account's plan is what
    refuses it — and a `400` would tell a client its request was malformed.
    """
    return ApiError(
        ErrorCode.SEAT_ALREADY_HELD,
        status.HTTP_409_CONFLICT,
        copy=SEAT_ALREADY_HELD,
    )


def activation_key_invalid() -> ApiError:
    """§19.6's redeem refusal, with one outcome for every cause."""
    return ApiError(
        ErrorCode.ACTIVATION_KEY_INVALID,
        status.HTTP_400_BAD_REQUEST,
        copy=ACTIVATION_KEY_INVALID,
    )
