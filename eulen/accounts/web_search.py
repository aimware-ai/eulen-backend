"""Whether Eulen may search the web for a person (§4.10.1, §10.9, §32.160).

**One answer, and every reader asks for it here**: the web rung before each search, whatever is
searching, and the account the person's own switch is drawn from. So what they see is what Eulen
does.

**Their own choice, wherever they made one.** Otherwise it is on exactly when they have accepted
texts that say it is on unless they turn it off (`consent.WEB_SEARCH_DEFAULT_VERSION`). An account
that accepted only earlier texts was told the opposite, and stays off.

It says nothing of how much: a plan's web-search allowance (§18.2) is asked where the search is
made, and still refuses.
"""

from __future__ import annotations

from datetime import date, datetime

from eulen.accounts import consent
from eulen.accounts.models import User


def _chose(user: User) -> bool:
    """Whether the person set it themselves.

    On is a choice even where it is not marked as one: only a person turns it on, and a release from
    before the mark may be running beside this one.
    """
    return user.web_search_chosen or user.web_search_enabled


def is_on(user: User, standing: consent.Standing) -> bool:
    """Whether web search is on for `user`, who has accepted what `standing` says."""
    if _chose(user):
        return user.web_search_enabled
    accepted = standing.accepted_version
    return accepted is not None and accepted >= consent.WEB_SEARCH_DEFAULT_VERSION


def on_from(user: User, standing: consent.Standing, *, now: datetime) -> date | None:
    """The day of the texts that turn web search on, for a person whose accepting them would: they
    never chose, and have not accepted texts that new. `None` for everyone else.

    It holds before that day and once those texts are in force, so Settings and the consent step
    can both say what is coming and offer to keep web search off. Texts put in force early turn it
    on when accepted all the same, so their day is told then too.

    `None` as well where the day has begun and older texts are in force, late or stepped back to:
    no day is then known, and one gone by would be a false promise.
    """
    if _chose(user) or is_on(user, standing):
        return None
    day = consent.WEB_SEARCH_DEFAULT_VERSION
    in_force = day <= consent.VERSION
    return day if in_force or now < consent.begins(day) else None


__all__ = ["is_on", "on_from"]
