"""Request and response bodies for §26.2's Session routes.

**Every profile field is independently optional, and absence is distinguished from
null.** `PATCH /v1/me/profile` with one field succeeds with all others absent (§5.4), and
a field explicitly sent as `null` is cleared. Both are needed: without the distinction a
field would be write-once, and a student who set a major could never remove it.

**`institutional_email_detected` appears nowhere in this module.** §5.1 is explicit that
detection unlocks nothing, grants no status, and is never surfaced as a badge or a gate.
The column exists solely for Track A's `user.registered` event (§23.2), and
`tests/eulen/accounts/test_routes.py` asserts it never reaches a response.

**No response discloses internal mechanics** (§26.3) — no model name, no retrieval tier,
no silo identity. What a client gets here is the student's own account, and the
`profile.context_changed` signal §5.6 asks it to render.

**Absence is the onboarding surface.** §5.4's nudge is client behaviour driven by which
profile fields are absent, and those are simply the null fields of `MeResponse`. There is
no completion flag and no progress field, because the product has no such concept
(§32.24) and adding one to a response is how it acquires one.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from eulen.accounts.models import Language, Role
from eulen.accounts.reference import MAX_NAME_LENGTH

FreeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
"""A non-empty string with surrounding whitespace removed.

`min_length=1` after stripping, so `"   "` is a validation error rather than a stored
blank. A student clearing a field sends `null`, which is a different and supported
thing — the empty string is neither, and silently storing it would produce a display
name that renders as nothing.
"""

ReferenceName = Annotated[FreeText, StringConstraints(max_length=MAX_NAME_LENGTH)]
"""A university or major name, bounded (see `reference.MAX_NAME_LENGTH`)."""


class ReferenceEntityResponse(BaseModel):
    """A university or major as a client sees it: an id and a name in their language."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    name: str
    """Resolved against `users.preferred_language`, falling back to the English name
    where no Arabic one is on file (§22.1). Whether the entity was curated is never
    disclosed: a student is not told their university was unrecognised."""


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
    residence: str | None
    university: ReferenceEntityResponse | None
    major: ReferenceEntityResponse | None
    preferred_language: Language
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
    """`PATCH /v1/me/profile` — §5.4's optional, non-blocking fields.

    `extra="forbid"` so a misspelled field is a `422` rather than a silent no-op. A
    profile edit that appears to succeed and changes nothing is the worst available
    outcome for a student who has just told Eulen what they study.
    """

    model_config = ConfigDict(extra="forbid")

    role: Role | None = Field(default=None)
    display_name: FreeText | None = Field(default=None)
    residence: FreeText | None = Field(default=None)
    university: ReferenceName | None = Field(default=None)
    major: ReferenceName | None = Field(default=None)
    """Free text, resolved onto a reference entity by alias, or stored as an uncurated
    entity when nothing matches (§4.2). A client sends what the student typed; it does
    not send an id, because the client has no way to know one."""


class PreferencesPatch(BaseModel):
    """`PATCH /v1/me/preferences`.

    One field, and deliberately one. §9.5's Preferences section also holds the reasoning
    dial and, later, web search — but each of those is *tier-gated* (§9.5, §10.2), and a
    setter shipped before its gate is a setting the server cannot refuse. They arrive
    with Phase 5 and Phase 8, alongside the entitlement checks that make them safe.

    `preferred_language` has no gate: it is the language every user-visible string this
    backend emits is resolved by (§22.1), so it has to be settable from the moment there
    are strings.
    """

    model_config = ConfigDict(extra="forbid")

    preferred_language: Language
