"""Request and response bodies for §26.2's Session routes.

**In a profile edit, absence is distinguished from null.** `PATCH /v1/me/profile` leaves alone a
field it does not carry and clears one sent as `null`. Without the distinction a field would be
write-once, and a researcher who picked a major could never remove it.

**`institutional_email_detected` appears nowhere in this module.** §5.1 is explicit that
detection unlocks nothing, grants no status, and is never surfaced as a badge or a gate.
The column exists solely for Track A's `user.registered` event (§23.2), and
`tests/eulen/accounts/test_routes.py` asserts it never reaches a response.

**No response discloses internal mechanics** (§26.3) — no model name, no retrieval tier,
no silo identity. What a client gets here is the student's own account, and the
`profile.context_changed` signal §5.6 asks it to render.

**What setup still has to ask is worked out, never stored** (§5.4, §32.24):
`MeResponse.profile_missing` lists the fields this person's role needs and the profile does not
hold. No completion flag exists to disagree with the profile, so a role that later needs another
field simply has it asked.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
)

from eulen.accounts.consent import ConsentReason
from eulen.accounts.models import Language, PictureSource, PresenceMode, ProfileField, Role
from eulen.accounts.reference import MAX_NAME_LENGTH

FreeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
"""A non-empty string with surrounding whitespace removed.

`min_length=1` after stripping, so `"   "` is a validation error rather than a stored
blank. A student clearing a field sends `null`, which is a different and supported
thing — the empty string is neither, and silently storing it would produce a display
name that renders as nothing.
"""

ProfileName = Annotated[FreeText, StringConstraints(max_length=MAX_NAME_LENGTH)]
"""A display name or residence, bounded — one ceiling for every free-text field in the profile
body.

`MAX_NAME_LENGTH` is the profile's own number (`reference.MAX_NAME_LENGTH`): a student's name
and where they live are the same kind of text a catalogue name is — rendered back and summarised
into region B (§4.6) — and one ceiling for both is what keeps the `PATCH` uniformly bounded.
Two hundred characters is longer than any real name of either kind, so a bound this size refuses
what is not a name without ever refusing one."""


def wall_clock(value: time) -> time:
    """A time of day to the minute, on the clock of the timezone given beside it."""
    if value.tzinfo is not None:
        raise ValueError("This is a wall-clock time; `timezone` names its zone.")
    return value.replace(second=0, microsecond=0)


class ReferenceEntityResponse(BaseModel):
    """A university or major as a client sees it: an id and a name in their language."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    """Resolved against `users.preferred_language`, falling back to the English name
    where no Arabic one is on file (§22.1). Whether the entity was curated is never
    disclosed: a student is not told their university was unrecognised."""


class PictureResponse(BaseModel):
    """A person's profile picture, as every response that shows a person carries it (§16.6).

    The bytes are served by `GET /v1/pictures/{id}?size=96|192|384`, with the same bearer token,
    to the picture's owner and to the people who share a study group with them. The id names those
    pixels for good — a replaced picture has a new id — so a client may cache what it fetched
    under an id for as long as it keeps it, and needs nothing else to know when to fetch again.
    """

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID


class OwnPictureResponse(PictureResponse):
    """The account's own picture, with where it came from: what the student's settings need to say
    what removing it will do — removing an upload shows the provider's picture where there is one,
    removing the provider's shows initials."""

    source: PictureSource


class MyPictureResponse(BaseModel):
    """`PUT` and `DELETE /v1/me/picture`: the picture the account shows now, or null where it shows
    initials."""

    model_config = ConfigDict(frozen=True)

    picture: OwnPictureResponse | None


class PictureCapabilities(BaseModel):
    """`GET /v1/capabilities/pictures` (§16.6): what a picture upload may be, published so a client
    checks a file before sending it and never compiles in a limit of its own."""

    model_config = ConfigDict(frozen=True)

    accepted_types: tuple[str, ...]
    """The media types a picture may be: JPEG, PNG and WebP. Never SVG."""

    max_bytes: int
    min_side: int
    """The shortest side, in pixels, a picture may have."""

    sizes: tuple[int, ...]
    """The square sizes, in pixels, `GET /v1/pictures/{id}` serves: the smallest one at least as
    large as the avatar's drawn size in device pixels is the one to ask for."""


class ConsentResponse(BaseModel):
    """Whether the account has to accept the Terms and the Privacy Policy, and what it accepted
    (§5.7)."""

    model_config = ConfigDict(frozen=True)

    required: bool
    """Whether to ask. While true, a request that would change something is refused with
    `consent_required`; reading, exporting, cancelling, deleting and keeping web search off are
    not."""

    reason: ConsentReason | None
    """`not_given` where the account accepted no version, `outdated` where it accepted an older
    one, and null where nothing is required."""

    version: date
    """The version in force: the one to show, and to send back with `POST /v1/me/consent`."""

    accepted_version: date | None
    accepted_at: datetime | None


class ConsentRequest(BaseModel):
    """`POST /v1/me/consent`: what the person agreed to, as they were shown it (§5.7).

    Each statement must be sent and be true. One the person did not make is not consent."""

    model_config = ConfigDict(extra="forbid")

    version: date
    """The version they were shown."""

    language: Language
    """The language they were shown it in."""

    terms: Literal[True]
    privacy_policy: Literal[True]
    processing_abroad: Literal[True]
    """They agree to their data being processed outside the Kingdom, and to it being passed to those
    who help provide Eulen. The Privacy Policy asks for the two together."""

    adult: Literal[True]
    """They are 18 or over."""


class MeResponse(BaseModel):
    """`GET /v1/me`, and the body every profile or preference edit returns."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    email: str
    email_verified: bool
    """§6.2's gate, as a fact rather than as a timestamp. The client renders a nudge from
    it; the exact instant verification happened is not a client concern."""

    role: Role | None
    display_name: str | None
    picture: OwnPictureResponse | None
    """The picture the account shows (§16.6): the student's upload, else their identity
    provider's, else null — and the client draws initials from `display_name`."""

    picture_suspended: bool
    """Whether an operator has suspended this account's ability to set a picture (§16.6): while
    true, `PUT /v1/me/picture` is refused with `picture_suspended`, so a client says so in place
    of offering an upload that cannot succeed. Removing the picture is still allowed."""

    presence_mode: PresenceMode
    """How the student's presence is shown to the people they share a study group with (§16.6),
    as they last set it with `PUT /v1/me/presence`."""

    residence: str | None
    country: str | None
    university: ReferenceEntityResponse | None
    major: ReferenceEntityResponse | None
    academic_year: int | None
    university_unlisted: bool
    """Whether this student or lecturer said their university is not in the catalogue (§32.24):
    then `university` and `major` are null and not owed."""

    profile_missing: tuple[ProfileField, ...]
    """What setup still has to ask, in the order it asks it (§5.4): empty once the profile holds
    everything this person's role needs. Worked out from the profile as it stands, never stored."""

    preferred_language: Language
    web_search_enabled: bool
    """Whether Eulen searches the web for this person (§10.9): as they last set it, or, where they
    never have, whether the texts they accepted say it does unless they turn it off (§32.160).

    Returned beside the other preferences so a client renders the switch in its real
    position without a second request. What it *costs* is a different question, answered by
    `GET /v1/capabilities`'s `budgets.web_search` — §18.2's separate pool, which a client
    shows as its own bar rather than folded into the general one, so a student who is out of
    web searches is never told they are out of messages.
    """

    web_search_on_from: date | None
    """The day of the texts that turn web search on, for a person whose accepting them would turn it
    on: they never chose, and have not accepted texts that new (§32.160).

    A client shown a date can say what is coming and offer to keep web search off, which is a
    `PATCH /v1/me/preferences` of `web_search_enabled: false`, answered before consent too. It is
    set before the day, in Settings, and once those texts are in force, in the consent step
    (`consent.required`). Null once the person has chosen either way or accepted, and where the day
    has come while older texts are still in force.
    """

    sounds_enabled: bool
    """Whether the client plays its interface sounds, as the student last set it — `true`
    until they turn it off (founder decision D4).

    The server stores it and never plays anything: the client applies it. Returned beside the
    other preferences so the Sounds switch renders in its real position without a second
    request, and so the choice follows the student to every browser they sign in from.
    """

    auto_resume: bool
    """Whether work a spent usage window refused waits and continues by itself when the window
    has something left again, as the student last set it — `true` until they turn it off (founder
    decision, 2026-12-13). Returned beside the other preferences so its switch renders in its real
    position without a second request.
    """

    reduce_motion: bool
    """Whether the student turned on Eulen's own "Reduce motion", as they last set it —
    `false` until they turn it on (founder decision D10).

    `false` means "follow the device", not "full motion": the client reduces motion when this
    is on or the device asks for it. The server stores it and never acts on it. Returned beside
    the other preferences so the switch renders in its real position without a second request,
    and so the choice follows the student to every browser they sign in from.
    """

    reasoning_default: str
    """§9.5's reasoning level, as the student last set it — or the served model's default
    where they never chose one, or chose one the served model no longer accepts.

    Returned so the composer can render the control in its current position without a
    second request, and so a client never has to remember a preference the server owns.
    Which levels exist, and which the tier *permits*, is a different question, answered by
    `GET /v1/capabilities`'s `reasoning` — a student whose plan paused keeps their level here
    and sees it locked there, which is §32.58's computed dormancy showing through exactly as
    it should.
    """

    council_reasoning_default: str
    """Council's own reasoning level (§13.4), resolved exactly as `reasoning_default` is: the
    student's stored choice, or the served model's default where they never chose one or chose
    one the served model no longer accepts.

    Independent of the Chat dial, so a client renders Council's control from its own value. It
    is returned on every tier, because it is the student's stored preference: a student whose
    plan pauses keeps it, and starting a session is what Council's entitlement gates (§19.5).
    """

    timezone: str | None
    """The IANA zone §14.2's scheduler and §17.2's streak both read, or null.

    **One stored value serving both, deliberately.** §14.2 must read a stored timezone
    because a task fires with no request in sight, and §17.2 computes a student's local
    day so that a 1am session does not fabricate a broken streak. Deriving it per request
    would give the two different answers for the same student, and the one that disagreed
    would be whichever happened to be consulted.
    """

    study_reminder_time: time | None
    """The time of day the student asked to be reminded to study, on `timezone`'s clock, or null for
    no reminder (§32.142)."""

    institution_admin: bool
    """Whether this account is an institution's one designated admin (§19.6) — whether
    `GET /v1/institution/seats`, `GET /v1/institution/usage` and its export answer it.

    Stated so a client offers the institution page only to the account it is for, and never
    probes the admin routes to find out: a refusal used as a signal is a request made to be
    refused, on every page load of every account. It discloses nothing new — the caller
    learns only a fact about their own account, which those routes would tell them anyway.
    """

    consent: ConsentResponse
    """Whether the account still has to accept the Terms and the Privacy Policy (§5.7)."""

    created_at: datetime


class SignalResponse(BaseModel):
    """One thing the client should render as a result of this edit.

    Currently only §5.6's `profile.context_changed`. A list rather than a single optional
    field, so a future edit that produces two signals does not change the response shape
    — and a typed `name` rather than free text, so a client branches on the signal and
    not on its copy.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    message: str
    """Fixed, voice-reviewed copy in the student's language — never model-generated
    (§32.25). Generating it would spend a student's credits on a settings edit."""


class ProfileResponse(BaseModel):
    """The body of `PATCH /v1/me/profile`: the account, plus anything to say about it."""

    model_config = ConfigDict(frozen=True)

    me: MeResponse
    signals: tuple[SignalResponse, ...] = ()


class ProfilePatch(BaseModel):
    """`PATCH /v1/me/profile` — who the person is and where they study, teach or research (§5.4).

    `extra="forbid"` so a misspelled field is a `422` rather than a silent no-op. A
    profile edit that appears to succeed and changes nothing is the worst available
    outcome for a student who has just told Eulen what they study.
    """

    model_config = ConfigDict(extra="forbid")

    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None = Field(default=None)
    """One of `GET /v1/catalogue/countries`, by its code."""

    role: Role | None = Field(default=None)
    display_name: ProfileName | None = Field(default=None)
    residence: ProfileName | None = Field(default=None)
    university_id: uuid.UUID | None = Field(default=None)
    major_id: uuid.UUID | None = Field(default=None)
    """Picked from the catalogue's lists (`GET /v1/catalogue/universities` and a university's
    `majors`), never typed: the profile only names what the catalogue holds. A major must be one the
    university offers, and is refused without a university."""

    academic_year: int | None = Field(default=None, ge=1, le=6)
    """The year of study a student is in."""

    university_unlisted: StrictBool | None = Field(default=None)
    """`true` when a student or lecturer's university is not in the catalogue: the university and
    major are cleared and no longer owed. Picking a university takes it back. `null` reads as
    `false`."""


class PreferencesPatch(BaseModel):
    """`PATCH /v1/me/preferences` — §9.5's Settings taxonomy, as far as it exists.

    **Every field is independently optional, and one left out keeps its value.** A student
    changing their language does not restate their reasoning setting. `null` reads as left out
    too, unlike in `ProfilePatch`, where it clears a value: a preference has no "unset" state
    to return to. Only `study_reminder_time` has one, and `null` turns it off.

    `preferred_language` has no gate: it is the language every user-visible string this backend
    emits is resolved by (§22.1), so it has to be settable from the moment there are strings.
    `reasoning_default` **is** gated, and the gate is server-side: it must be a level the served
    model accepts, Idle may select every level but the most intensive, and a level outside either is
    refused rather than quietly stored or quietly downgraded (§9.5). `web_search_enabled` shipped
    with Phase 8 on the same discipline — a setter never ships before the mechanism that makes it
    mean something — and what makes it safe is not a tier gate but the separate quota it draws
    (§18.2): the capability is on every plan, and what differs is how much of it a window buys.
    `council_reasoning_default` is the dial a Council session is sized and run at
    (`agent.council.start`), so it ships now that Council does, under the Chat dial's gate and
    Council's own entitlement. `sounds_enabled` has no gate: whether the client plays interface
    sounds is a presentation preference on every plan (founder decision D4), and neither has
    `reduce_motion`, the client's own "Reduce motion" setting (founder decision D10).
    """

    model_config = ConfigDict(extra="forbid")

    preferred_language: Language | None = Field(default=None)
    reasoning_default: str | None = Field(default=None, max_length=64)
    council_reasoning_default: str | None = Field(default=None, max_length=64)
    """Council's own dial (§13.4, §9.5), stored apart from `reasoning_default` so the two vary
    independently.

    Gated like the Chat dial and by Council's own entitlement: it must be a level the served
    model accepts, and only a plan that includes Council may set it, within that plan's
    reasoning ceiling. Council is not part of any other plan, so a setting for it there would
    be a control for a capability that plan does not have (`EULEN_UX_BLUEPRINT.md` §4.6).
    """

    web_search_enabled: bool | None = Field(default=None)
    """§4.10.1's one toggleable retrieval source (§10.9).

    A plain boolean rather than a mode: once enabled, invocation within it is agentic and
    per-turn, and **the student never fires individual queries** (§4.10.1). What they set is
    whether the router may reach the general web on their behalf at all, not when.

    **Either value is recorded as their choice, the one already showing included** (§32.160): a
    `false` sent while web search is off by default keeps it off once the default is on. `false` is
    taken before consent as well (§5.7), and holds when the person accepts.
    """

    sounds_enabled: bool | None = Field(default=None)
    """Whether the client plays its interface sounds (founder decision D4).

    No gate: it is a presentation preference on every plan, applied by the client and never
    by the server.
    """

    auto_resume: bool | None = Field(default=None)
    """Whether work a spent usage window refused waits and continues by itself when the window
    has something left again (founder decision, 2026-12-13): a message waits in its thread's
    queue, and a task occurrence is booked again, for the instant the window admits it.

    No gate: it changes when a plan's own allowance is used, never how much of it there is.
    Turned off, nothing new waits: a message a spent window refuses is refused, as before the
    setting. A message already waiting keeps its place and its instant, and may be withdrawn.
    """

    reduce_motion: bool | None = Field(default=None)
    """Whether the client reduces motion even when the device does not ask it to (founder
    decision D10).

    No gate, for the reason `sounds_enabled` has none. `false` returns the client to following
    the device; it never forces full motion on a device that asks for less.
    """

    timezone: str | None = Field(default=None, max_length=64)
    """The student's IANA timezone (§14.2, §17.2), stored on the profile.

    **Set from the device, once, rather than sent per request.** §17.2 defines the streak's
    day boundary as the student's local day and names the profile timezone as its source;
    §14.2 requires a stored timezone because a scheduled task fires with no request in
    sight and forbids inferring one from context. A per-request header would satisfy the
    first and not the second, and the two would then disagree about which day a Sunday-
    midnight turn belonged to.

    Validated as a real IANA name in the route: an unrecognised zone is refused rather than
    stored, because §14.2 already refuses a *task* whose timezone is unknown and a stored
    value that only fails later would move that refusal somewhere nobody is looking.
    """

    study_reminder_time: Annotated[time, AfterValidator(wall_clock)] | None = Field(default=None)
    """The time of day to be reminded to study, to the minute, on `timezone`'s clock (§32.142).

    The one preference here a `null` clears: sent as null it turns the reminder off, and left out it
    changes nothing. Refused where the account has no timezone and the request carries none, because
    a time on no clock never comes.
    """
