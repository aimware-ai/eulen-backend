"""What a browser, a mailbox and the mock providers look like to the test driver.

`Browser` is a cookie-keeping HTTP client that follows redirects one hop at a time, because the
interesting part of every flow is *where it stops*: a candidate that answers a forged callback
with a redirect carrying a session has failed, and one that answers with an error page has not.
Requests addressed to a mocked provider's real hostname are carried to the mock's published
port with the original `Host` header; the mock's certificate is checked against the bake-off CA
rather than skipped, and carries `127.0.0.1` as a subject alternative name for exactly this.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx2

from tools.identity_bakeoff.mock_providers import ALL_HOSTS

MAX_HOPS = 25


def pkce_pair() -> tuple[str, str]:
    """A `(code_verifier, S256 code_challenge)` pair."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


def random_token(n: int = 16) -> str:
    return secrets.token_urlsafe(n)


@dataclass(slots=True)
class Form:
    """One HTML form: where it posts, and every named field with its current value."""

    action: str
    method: str
    fields: dict[str, str]
    form_id: str = ""


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self._current: Form | None = None
        self.title = ""
        self._in_title = False
        self._skipping = 0
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: (value or "") for key, value in attrs}
        if tag in ("script", "style"):
            self._skipping += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "form":
            self._current = Form(
                action=values.get("action", ""),
                method=values.get("method", "get").lower(),
                fields={},
                form_id=values.get("id", ""),
            )
            self.forms.append(self._current)
        elif tag in ("input", "textarea", "select") and self._current is not None:
            name = values.get("name")
            kind = values.get("type", "text").lower()
            if name and kind not in ("submit", "button", "image", "checkbox", "radio"):
                self._current.fields.setdefault(name, values.get("value", ""))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skipping = max(0, self._skipping - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "form":
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._skipping:
            return
        if self._in_title:
            self.title += data
        elif data.strip():
            self.text.append(data.strip())


def parse_page(markup: str) -> _FormParser:
    parser = _FormParser()
    parser.feed(markup)
    return parser


@dataclass(slots=True)
class Hop:
    method: str
    url: str
    status: int
    location: str | None = None
    note: str = ""


@dataclass(slots=True)
class FollowResult:
    """Where a redirect chain ended."""

    stopped_at: str | None
    response: httpx2.Response | None
    hops: list[Hop] = field(default_factory=list)

    @property
    def page(self) -> _FormParser | None:
        if self.response is None:
            return None
        return parse_page(self.response.text)


@dataclass(slots=True)
class _Cookie:
    name: str
    value: str
    path: str
    host: str


class Browser:
    """A stateful, redirect-by-redirect HTTP client that can reach the mocked provider hosts.

    Cookies are kept by this class rather than by the HTTP library's jar: the flows run against
    `http://localhost`, where a real browser accepts a `Secure` cookie and a library jar does
    not, so honouring `Secure` and `SameSite` here would make every candidate that sets them
    look broken. The cookie's name, value, path and host are kept; its other attributes are
    recorded in `cookie_log` as evidence of what each candidate asks a browser to do.
    """

    def __init__(self, ca_file: Path, mock_tls_port: int) -> None:
        self._mock_port = mock_tls_port
        self.client = httpx2.AsyncClient(follow_redirects=False, verify=str(ca_file), timeout=60.0)
        self._cookies: list[_Cookie] = []
        self.cookie_log: list[str] = []

    async def aclose(self) -> None:
        await self.client.aclose()

    def clear_cookies(self) -> None:
        self._cookies.clear()

    def _cookie_header(self, host: str, path: str) -> str | None:
        matching = [
            cookie
            for cookie in self._cookies
            if cookie.host == host
            and (
                cookie.path == "/"
                or path == cookie.path
                or path.startswith(cookie.path if cookie.path.endswith("/") else cookie.path + "/")
            )
        ]
        matching.sort(key=lambda cookie: len(cookie.path), reverse=True)
        return "; ".join(f"{c.name}={c.value}" for c in matching) or None

    def _ingest(self, host: str, request_path: str, response: httpx2.Response) -> None:
        for raw in response.headers.get_list("set-cookie"):
            pieces = [piece.strip() for piece in raw.split(";")]
            name, _, value = pieces[0].partition("=")
            attributes = {
                key.lower(): rest for key, _, rest in (piece.partition("=") for piece in pieces[1:])
            }
            self.cookie_log.append(
                f"{name} " + " ".join(sorted(key for key in attributes if key != "expires"))
            )
            path = attributes.get("path") or request_path.rsplit("/", 1)[0] or "/"
            self._cookies = [
                c
                for c in self._cookies
                if not (c.name == name and c.path == path and c.host == host)
            ]
            expired = value == "" or (
                attributes.get("max-age", "1").lstrip("-").isdigit()
                and int(attributes.get("max-age", "1")) <= 0
            )
            if not expired:
                self._cookies.append(_Cookie(name, value, path, host))

    async def request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx2.Response:
        parts = urlsplit(url)
        send_headers = dict(headers or {})
        target = url
        host = parts.netloc
        if parts.hostname in ALL_HOSTS:
            target = parts._replace(scheme="https", netloc=f"127.0.0.1:{self._mock_port}").geturl()
            send_headers["Host"] = parts.hostname or ""
        cookie = self._cookie_header(host, parts.path or "/")
        if cookie is not None:
            send_headers["Cookie"] = cookie
        response = await self.client.request(
            method, target, data=data, json=json, headers=send_headers, params=params
        )
        self._ingest(host, parts.path or "/", response)
        self.client.cookies.clear()
        return response

    async def follow(
        self,
        response: httpx2.Response,
        origin: str,
        *,
        stop: Callable[[str], bool],
        submit_hidden_forms: bool = True,
    ) -> FollowResult:
        """Follow redirects (and bare auto-submit forms) from `response` until `stop(url)`.

        `origin` is the logical URL the response answered, which differs from the request URL
        when the request went to the mock.
        """
        hops: list[Hop] = []
        current = origin
        for _ in range(MAX_HOPS):
            location = response.headers.get("location")
            hops.append(Hop(response.request.method, current, response.status_code, location))
            if response.status_code in (301, 302, 303, 307, 308) and location:
                nxt = urljoin(current, location)
                if stop(nxt):
                    return FollowResult(nxt, response, hops)
                response = await self.request("GET", nxt)
                current = nxt
                continue
            page = (
                parse_page(response.text)
                if "html" in response.headers.get("content-type", "")
                else None
            )
            if (
                submit_hidden_forms
                and page is not None
                and len(page.forms) == 1
                and page.forms[0].method == "post"
                and len(response.text) < 4000
                and "password" not in page.forms[0].fields
            ):
                form = page.forms[0]
                target = urljoin(current, form.action)
                hops.append(Hop("POST", target, 0, None, "auto-submitted hidden form"))
                if stop(target):
                    return FollowResult(target, response, hops)
                response = await self.request("POST", target, data=form.fields)
                current = target
                continue
            return FollowResult(None, response, hops)
        raise RuntimeError(f"more than {MAX_HOPS} redirects from {origin}")


def query_of(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    merged = parse_qs(parts.query)
    merged.update(parse_qs(parts.fragment))
    return {key: values[0] for key, values in merged.items()}


class Mailpit:
    """The mail sink's HTTP API."""

    def __init__(self, base: str) -> None:
        self._base = base.rstrip("/")
        self._client = httpx2.AsyncClient(timeout=15.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def clear(self) -> None:
        await self._client.delete(f"{self._base}/api/v1/messages")

    async def count(self) -> int:
        response = await self._client.get(f"{self._base}/api/v1/messages?limit=1")
        return int(response.json().get("total", 0))

    async def wait_for(
        self, recipient: str, *, seen: int = 0, timeout: float = 30.0, interval: float = 0.4
    ) -> dict[str, Any]:
        """The newest message to `recipient` once more than `seen` have arrived for it."""
        import asyncio
        import time

        started = time.monotonic()
        while time.monotonic() - started < timeout:
            response = await self._client.get(
                f"{self._base}/api/v1/search", params={"query": f"to:{recipient}"}
            )
            listing: list[dict[str, Any]] = response.json().get("messages", [])
            if len(listing) > seen:
                newest = listing[0]
                full = await self._client.get(f"{self._base}/api/v1/message/{newest['ID']}")
                message: dict[str, Any] = full.json()
                message["_arrived_after"] = round(time.monotonic() - started, 2)
                return message
            await asyncio.sleep(interval)
        raise TimeoutError(f"no mail for {recipient} within {timeout:.0f}s")

    async def received(self, recipient: str) -> int:
        response = await self._client.get(
            f"{self._base}/api/v1/search", params={"query": f"to:{recipient}"}
        )
        return len(response.json().get("messages", []))


_LINK = re.compile(r"https?://[^\s\"'<>)]+")
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def links_in(message: dict[str, Any]) -> list[str]:
    body = f"{message.get('Text', '')}\n{message.get('HTML', '')}"
    return [html.unescape(link).rstrip(".,;") for link in _LINK.findall(body)]


def code_in(message: dict[str, Any]) -> str | None:
    match = _CODE.search(str(message.get("Text", "")) or str(message.get("HTML", "")))
    return match.group(1) if match else None


class MockControl:
    """The mock providers' control port."""

    def __init__(self, base: str) -> None:
        self._base = base.rstrip("/")
        self._client = httpx2.AsyncClient(timeout=15.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def queue(self, provider: str, **identity: Any) -> None:
        response = await self._client.post(
            f"{self._base}/_ctl/identity", json={"provider": provider, **identity}
        )
        response.raise_for_status()

    async def reset(self) -> None:
        (await self._client.post(f"{self._base}/_ctl/reset")).raise_for_status()

    async def log(self, since: int = 0) -> list[dict[str, Any]]:
        response = await self._client.get(f"{self._base}/_ctl/log", params={"since": str(since)})
        entries: list[dict[str, Any]] = response.json()
        return entries

    async def log_length(self) -> int:
        return len(await self.log())


def with_query(url: str, **params: str) -> str:
    parts = urlsplit(url)
    joined = (parts.query + "&" if parts.query else "") + urlencode(params)
    return parts._replace(query=joined).geturl()
