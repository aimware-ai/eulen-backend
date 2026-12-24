"""Zotero's Web API — an API key, obtained by OAuth 1.0a's three legs (§16.1, §32.53).

**OAuth obtains the key and does not sign a read**, as Zotero documents
(https://www.zotero.org/support/dev/web_api/v3/oauth). The last leg answers with an API key for the
student's library, and every read presents it in the `Zotero-API-Key` header. Zotero does not look
for a signature on a read: one sent signed is anonymous, and a private library refuses it. After
the key is obtained, only its deletion is signed (`revoke_key`).

**Signing, not transport, comes from `oauthlib`.** Zotero's request-token, authorize and
access-token endpoints are three plain HTTP calls; what is genuinely correctness-critical
is the HMAC-SHA1 signature over each request's method, URL and parameters, and that is
exactly the surface §21's core-component discipline says to adopt rather than hand-roll
(the same reasoning already recorded for `python-dateutil` and `pyjwt`). `oauthlib.oauth1.
Client` signs a request and returns the signed URL/headers/body; the actual HTTP call
still goes through the shared `httpx2` client, so nothing here builds a second connection
pool.

**No credential is stored in this module.** `ReferenceManagerConnection` is where a
student's access token lives once obtained; this module only knows how to obtain one and
how to call the API with it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, urlencode

import httpx2
from oauthlib.oauth1 import SIGNATURE_HMAC_SHA1, SIGNATURE_TYPE_QUERY
from oauthlib.oauth1 import Client as OAuth1Client

from eulen.services.backoff import retry_after_delay
from eulen.workspace.reference_manager.entries import (
    UNTITLED,
    Author,
    ImportedEntry,
    iso_date,
    page_range,
    stated,
    whole_date,
    year_from_date,
)

logger = logging.getLogger(__name__)

REQUEST_TOKEN_URL: Final = "https://www.zotero.org/oauth/request"
AUTHORIZE_URL: Final = "https://www.zotero.org/oauth/authorize"
ACCESS_TOKEN_URL: Final = "https://www.zotero.org/oauth/access"
API_BASE_URL: Final = "https://api.zotero.org"

ITEMS_PAGE_SIZE: Final = 100
"""Zotero's own maximum `limit` per page of `/users/{id}/items`."""


MAX_WAIT_SECONDS: Final = 60.0
"""The longest single wait a sync honours inside its own run.

Zotero says how long to stay away (`Backoff`, `Retry-After`) and a client must obey. A wait this
long or shorter is slept through, because the import is one student's own request and an
answer a minute late beats a failed one; a longer one is handed back as
`ZoteroRateLimitedError`, which the job turns into a deferred retry rather than a worker held
asleep for as long as Zotero cares to ask."""

MAX_TOTAL_WAIT_SECONDS: Final = 180.0
"""The most one sync sleeps in all. A library of 2,000 entries is twenty pages, and a service
that asks for a pause after every one of them is overloaded: the run stops there and is retried
later, so it holds no worker (the queue's job timeout is 900 s) and no connection."""

MAX_RATE_LIMIT_RETRIES: Final = 4
"""Consecutive `429`s or `503`s one page is re-asked through before the run gives up on it."""

INITIAL_BACKOFF_SECONDS: Final = 2.0
"""The first exponential wait after a `429` that states none (2, 4, 8, 16 seconds). Zotero asks
for "an exponential backoff if `Retry-After` isn't provided"."""


class ZoteroError(RuntimeError):
    """A Zotero API or OAuth call did not succeed."""


class ZoteroUnauthorizedError(ZoteroError):
    """Zotero refused the key (`401`, `403`): the student revoked it, or it was deleted. Nothing
    this backend does renews it — only the student connecting again."""


class ZoteroRateLimitedError(ZoteroError):
    """Zotero asked Eulen to stay away for longer than a sync may sleep.

    Carries what Zotero stated (or the next exponential step where it stated nothing) so the job
    can defer its retry by exactly that, rather than by a generic backoff that may be shorter
    than the instruction it is supposed to honour.
    """

    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"Zotero asked for {retry_after_seconds:.0f}s before the next request")


sleep = asyncio.sleep
"""The wait, as a module attribute so a test spends none of it."""


@dataclass(frozen=True, slots=True)
class RequestToken:
    """The first leg's result — handed back to the student as the authorize URL, and
    held server-side (signed, short-lived) until the callback returns."""

    token: str
    secret: str

    def authorize_url(self) -> str:
        return f"{AUTHORIZE_URL}?oauth_token={self.token}"


@dataclass(frozen=True, slots=True)
class ZoteroCredentials:
    """The third leg's result — what `reference_manager_connections` stores."""

    access_token: str
    access_token_secret: str
    """The student's API key. Zotero issues one key and returns it as the token and its secret
    alike; its own example reads it from the secret, and so does every call here."""

    user_id: str


def _client(
    client_id: str,
    client_secret: str,
    *,
    resource_owner_key: str | None = None,
    resource_owner_secret: str | None = None,
) -> OAuth1Client:
    return OAuth1Client(
        client_id,
        client_secret=client_secret,
        resource_owner_key=resource_owner_key,
        resource_owner_secret=resource_owner_secret,
        signature_method=SIGNATURE_HMAC_SHA1,
        signature_type=SIGNATURE_TYPE_QUERY,
    )


async def request_authorization(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
) -> RequestToken:
    """OAuth1's first leg: obtain a request token, ahead of sending the student to
    Zotero's own authorize page."""
    client = _client(client_id, client_secret)
    request_uri = f"{REQUEST_TOKEN_URL}?{urlencode({'oauth_callback': redirect_uri})}"
    url, _headers, _body = client.sign(request_uri, http_method="GET")
    response = await http.get(url)
    if response.status_code != httpx2.codes.OK:
        raise ZoteroError(f"Zotero request-token call failed: {response.status_code}")
    parsed = dict(parse_qsl(response.text))
    token = parsed.get("oauth_token")
    secret = parsed.get("oauth_token_secret")
    if not token or not secret:
        raise ZoteroError("Zotero request-token response carried no token")
    return RequestToken(token=token, secret=secret)


async def exchange_verifier(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    request_token: RequestToken,
    verifier: str,
) -> ZoteroCredentials:
    """OAuth1's third leg: the callback's `oauth_verifier`, exchanged for the student's
    long-lived API key."""
    client = _client(
        client_id,
        client_secret,
        resource_owner_key=request_token.token,
        resource_owner_secret=request_token.secret,
    )
    access_uri = f"{ACCESS_TOKEN_URL}?{urlencode({'oauth_verifier': verifier})}"
    url, _headers, _body = client.sign(access_uri, http_method="GET")
    response = await http.get(url)
    if response.status_code != httpx2.codes.OK:
        raise ZoteroError(f"Zotero access-token call failed: {response.status_code}")
    parsed = dict(parse_qsl(response.text))
    access_token = parsed.get("oauth_token")
    access_token_secret = parsed.get("oauth_token_secret")
    user_id = parsed.get("userID")
    if not access_token or not access_token_secret or not user_id:
        raise ZoteroError("Zotero access-token response was incomplete")
    return ZoteroCredentials(
        access_token=access_token,
        access_token_secret=access_token_secret,
        user_id=user_id,
    )


@dataclass(frozen=True, slots=True)
class Fetched:
    """What one run read of a library, and where the next run starts."""

    entries: tuple[ImportedEntry, ...]
    resume_at: int | None
    """The offset the next run reads from, or `None` where this run reached the library's end."""

    wait_seconds: float = 0.0
    """How long Zotero asked to be left alone before that next run: the refusal that stopped
    this one, or a `Backoff` on its last page; `0` where it asked for nothing."""

    limited: bool = False
    """Whether Zotero's refusal, rather than the run's ceiling, is what ended this run."""


async def fetch_items(
    http: httpx2.AsyncClient,
    *,
    credentials: ZoteroCredentials,
    max_entries: int,
    start: int = 0,
) -> Fetched:
    """Up to `max_entries` top-level bibliographic items of this student's Zotero library, read
    from offset `start` (§16.1).

    **One run of a sync, not the whole of it.** A library larger than one run writes is read
    across several, each beginning where the last stopped (`Fetched.resume_at`); every run
    starting again at the first item meant the rest of a library past the ceiling was never
    read at all. The order is **oldest-added first** so an offset names the same item from one
    run to the next: Zotero's default, most recently modified first, moves an item edited between
    two runs to the front and shifts every offset after it.

    **A pause Zotero asks for that this run cannot sleep through ends the run, not its work.**
    What was read is returned with where to resume and how long to wait; the items already read
    were discarded before, and every retry began again from the first page, so a library throttled
    on every page could never finish. Only a run that read nothing raises
    `ZoteroRateLimitedError` — there is nothing to keep, and the job defers itself as before.

    `itemType=-attachment || note` leaves out attachments and notes — the leading `-` negates
    both — which carry no bibliographic fields of their own. Zotero already models an attached
    PDF as a child of the item it belongs to, so nothing here is a request to also fetch one
    (§16.1's import is metadata, not a file sync).
    """
    entries: list[ImportedEntry] = []
    offset = start
    waits = _Waits()
    pause = 0.0
    while len(entries) < max_entries:
        limit = min(ITEMS_PAGE_SIZE, max_entries - len(entries))
        query = urlencode(
            {
                "format": "json",
                "itemType": "-attachment || note",
                "sort": "dateAdded",
                "direction": "asc",
                "limit": str(limit),
                "start": str(offset),
            }
        )
        items_uri = f"{API_BASE_URL}/users/{credentials.user_id}/items?{query}"
        try:
            # Zotero's `Backoff` asks for the fewest requests that keep the data consistent and
            # then silence for the stated time. The next page is the next request this import
            # needs, so it waits out the pause before it is made.
            await waits.wait(pause)
            response = await _get(http, credentials, items_uri, waits)
        except ZoteroRateLimitedError as asked:
            if not entries:
                raise
            return Fetched(
                entries=tuple(entries),
                resume_at=offset,
                wait_seconds=asked.retry_after_seconds,
                limited=True,
            )
        pause = _backoff_seconds(response)
        try:
            page = response.json()
        except ValueError as error:
            raise ZoteroError("Zotero answered with something that is not JSON") from error
        if not isinstance(page, list) or not page:
            return Fetched(entries=tuple(entries), resume_at=None)
        # Never more than was asked for, so a run stays within its ceiling and the offset counts
        # exactly what was read.
        page = page[:limit]
        entries.extend(_from_zotero_item(item) for item in page if isinstance(item, dict))
        offset += len(page)
        if len(page) < limit or _read_to_end(response, offset):
            return Fetched(entries=tuple(entries), resume_at=None)
    # A `Backoff` on the page that filled the run still binds the next request, which is now the
    # next run's first: it is deferred by the pause, not sent into the silence Zotero asked for.
    return Fetched(entries=tuple(entries), resume_at=offset, wait_seconds=pause)


def _read_to_end(response: httpx2.Response, offset: int) -> bool:
    """Whether `offset` is past the last item, by Zotero's `Total-Results` count.

    Without it a library of exactly one run's size could not be told from a longer one, and was
    reported as having more to come when nothing did. Absent or unreadable, the next page — empty
    or short — says so instead.
    """
    total = response.headers.get("total-results", "")
    return total.isdecimal() and offset >= int(total)


class _Waits:
    """What one sync has slept, held to `MAX_WAIT_SECONDS` a wait and `MAX_TOTAL_WAIT_SECONDS` in
    all, so no instruction from Zotero can hold a worker for longer than a sync is worth."""

    def __init__(self) -> None:
        self._spent = 0.0

    async def wait(self, seconds: float) -> None:
        if seconds <= 0.0:
            return
        if seconds > MAX_WAIT_SECONDS or self._spent + seconds > MAX_TOTAL_WAIT_SECONDS:
            raise ZoteroRateLimitedError(seconds)
        logger.info("Zotero asked for a pause; waiting", extra={"zotero_wait_seconds": seconds})
        self._spent += seconds
        await sleep(seconds)


def _backoff_seconds(response: httpx2.Response) -> float:
    """The `Backoff` header as seconds — on any response, successful ones included — or `0`."""
    delay = retry_after_delay(response.headers.get("backoff"))
    return delay.total_seconds() if delay is not None else 0.0


async def _get(
    http: httpx2.AsyncClient, credentials: ZoteroCredentials, uri: str, waits: _Waits
) -> httpx2.Response:
    """One authenticated read, re-asked through Zotero's `429` and `503` until it is answered.

    A `429` or `503` is waited out for the seconds `Retry-After` states, or exponentially (2, 4,
    8, 16) where it states none; a wait longer than a sync may sleep, or more refusals in a row
    than `MAX_RATE_LIMIT_RETRIES`, raises `ZoteroRateLimitedError` for the job to defer. Any other
    status that is not a success is a `ZoteroError`, as before.
    """
    refusals = 0
    while True:
        response = await http.get(uri, headers={"Zotero-API-Key": credentials.access_token_secret})
        if response.status_code == httpx2.codes.OK:
            return response
        if response.status_code in (httpx2.codes.UNAUTHORIZED, httpx2.codes.FORBIDDEN):
            raise ZoteroUnauthorizedError("Zotero refused the key")
        if response.status_code not in (
            httpx2.codes.TOO_MANY_REQUESTS,
            httpx2.codes.SERVICE_UNAVAILABLE,
        ):
            raise ZoteroError(f"Zotero items call failed: {response.status_code}")
        stated = retry_after_delay(response.headers.get("retry-after"))
        wait = (
            stated.total_seconds()
            if stated is not None
            else INITIAL_BACKOFF_SECONDS * 2.0**refusals
        )
        refusals += 1
        if refusals > MAX_RATE_LIMIT_RETRIES:
            raise ZoteroRateLimitedError(wait)
        await waits.wait(wait)


async def revoke_key(
    http: httpx2.AsyncClient,
    *,
    client_id: str,
    client_secret: str,
    credentials: ZoteroCredentials,
) -> bool:
    """Delete the API key this connection was issued, at Zotero, and say whether Zotero did.

    Zotero documents `DELETE /keys/<key>` for "a client that created the key originally using
    OAuth", which is this one, and signing the call says so. A key already gone is a
    disconnection that has happened (`404`, `403`): reported as revoked. Any other failure is
    `False` and the caller still removes the connection — the student asked to disconnect, and
    a vendor that cannot be reached must not keep the grant alive on our side.
    """
    client = _client(
        client_id,
        client_secret,
        resource_owner_key=credentials.access_token,
        resource_owner_secret=credentials.access_token_secret,
    )
    url, _headers, _body = client.sign(
        f"{API_BASE_URL}/keys/{credentials.access_token_secret}", http_method="DELETE"
    )
    try:
        response = await http.delete(url)
    except httpx2.HTTPError:
        logger.warning("Zotero key could not be revoked: no answer", exc_info=True)
        return False
    if response.status_code in (
        httpx2.codes.OK,
        httpx2.codes.NO_CONTENT,
        httpx2.codes.FORBIDDEN,
        httpx2.codes.NOT_FOUND,
    ):
        return True
    logger.warning("Zotero key could not be revoked", extra={"zotero_status": response.status_code})
    return False


_PRIMARY_CREATOR_TYPES: Final[dict[str, str]] = {
    "artwork": "artist",
    "audioRecording": "performer",
    "bill": "sponsor",
    "computerProgram": "programmer",
    "film": "director",
    "hearing": "contributor",
    "interview": "interviewee",
    "map": "cartographer",
    "patent": "inventor",
    "podcast": "podcaster",
    "presentation": "presenter",
    "radioBroadcast": "creator",
    "tvBroadcast": "director",
    "videoRecording": "creator",
}
"""The item types whose primary creator is not `author`, per Zotero's own schema
(`https://api.zotero.org/schema`, version 42). The primary creator is who a citation names
as the work's maker; every other type's is `author`."""

_TITLE_FIELDS: Final = ("title", "caseName", "nameOfAct", "subject")
"""Where an item keeps its title: a case, a statute and an email each name theirs otherwise."""

_DATE_FIELDS: Final = ("date", "dateDecided", "dateEnacted", "issueDate")
"""Where an item keeps its date: a case, a statute and a patent each name theirs otherwise."""

_VENUE_FIELDS: Final = (
    # The `publicationTitle` base field, under each item type's own name for it.
    "publicationTitle",
    "bookTitle",
    "proceedingsTitle",
    "encyclopediaTitle",
    "dictionaryTitle",
    "websiteTitle",
    "forumTitle",
    "blogTitle",
    "programTitle",
    "sessionTitle",
    "conferenceName",
    # The `publisher` base field: a book's publisher, a thesis's university, a report's
    # institution, and the rest of that family.
    "publisher",
    "university",
    "institution",
    "company",
    "label",
    "distributor",
    "studio",
    "network",
    "repository",
)
"""Where an item keeps its venue, in the order it is preferred. Zotero's item JSON names a
field by its item type's own name, so a thesis has `university` and no `publisher` and a
conference paper `proceedingsTitle` and no `publicationTitle`; reading only the first two
names left every book, thesis, report and conference paper without a venue."""


def _first(fields: dict[str, object], names: tuple[str, ...]) -> str | None:
    """What `fields` holds under the first of `names` it states."""
    return next((str(fields[name]) for name in names if fields.get(name)), None)


def _creators(creators: object, wanted: str, primary: str) -> tuple[Author, ...]:
    """The creators of one type; one with no stated type is of the item's `primary` type."""
    if not isinstance(creators, list):
        return ()
    return tuple(
        Author(
            given=str(creator.get("firstName", "")),
            family=str(creator.get("lastName", "")),
            literal=str(creator.get("name", "")),
        )
        for creator in creators
        if isinstance(creator, dict) and creator.get("creatorType", primary) == wanted
    )


def _from_zotero_item(item: dict[str, object]) -> ImportedEntry:
    data = item.get("data")
    fields = data if isinstance(data, dict) else {}
    item_type = str(fields.get("itemType") or "")
    primary = _PRIMARY_CREATOR_TYPES.get(item_type, "author")
    creators = fields.get("creators")
    # **Only the item's primary creators are its authors.** Zotero lists every contributor in
    # one array with a `creatorType` — an edited book's editors, a translation's translator, a
    # chapter's book editors beside its author — and taking all of them made each an author of
    # the work in the bibliography a student hands in. Its editors are kept as editors, and the
    # rest stay in `raw`, where Zotero put them. A creator with no stated type is the primary
    # one: that is Zotero's default.
    authors = _creators(creators, primary, primary)
    meta = item.get("meta")
    # `meta.parsedDate` is Zotero's own reading of the free-text `date` (`2019-05-01`, `2019`);
    # the text is read only where Zotero could not parse it.
    parsed = meta.get("parsedDate") if isinstance(meta, dict) else None
    date = _first(fields, _DATE_FIELDS)
    year = year_from_date(str(parsed)) if parsed else None
    if year is None:
        year = year_from_date(date)
    return ImportedEntry(
        title=_first(fields, _TITLE_FIELDS) or UNTITLED,
        authors=authors,
        year=year,
        doi=str(fields["DOI"]) if fields.get("DOI") else None,
        venue=_first(fields, _VENUE_FIELDS),
        url=str(fields.get("url")) if fields.get("url") else None,
        abstract=str(fields["abstractNote"]) if fields.get("abstractNote") else None,
        volume=stated(fields.get("volume")),
        issue=stated(fields.get("issue")),
        pages=page_range(fields.get("pages")),
        publisher=stated(fields.get("publisher")),
        place=stated(fields.get("place")),
        edition=stated(fields.get("edition")),
        editors=() if primary == "editor" else _creators(creators, "editor", primary),
        published_on=iso_date(parsed) or iso_date(date),
        accessed_on=whole_date(fields.get("accessDate")),
        item_type=item_type or None,
        vendor_item_id=str(item.get("key")) if item.get("key") else None,
        raw=dict(fields),
    )


__all__ = [
    "Fetched",
    "RequestToken",
    "ZoteroCredentials",
    "ZoteroError",
    "ZoteroRateLimitedError",
    "ZoteroUnauthorizedError",
    "exchange_verifier",
    "fetch_items",
    "request_authorization",
    "revoke_key",
]
