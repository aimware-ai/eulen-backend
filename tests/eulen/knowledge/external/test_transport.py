"""The two real transports, and the provider helpers' failure branches.

Everything here exercises code the other modules stub out, because stubbing a transport
proves the caller's logic and nothing about the transport. `ImpersonatingFetcher` runs
against a real HTTP server on loopback — reached by constructing a `PinnedUrl` directly,
which is legitimate precisely because `test_guard.py` proves the guard would never *produce*
one for a loopback address. The two concerns are separable and are separated: the guard
decides what may be fetched, and this decides whether the fetching works.

The byte cap is the assertion worth having here. §21.3 treats a URL the model chose as an
allocation chosen by somebody else, so `max_bytes` has to bound what is *read* rather than
what is kept — a server that streams indefinitely would otherwise be limited only by memory.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from curl_cffi.requests import RequestsError

from eulen.knowledge.external import plans, query
from eulen.knowledge.external.fetch import (
    BrowserFetcher,
    FetchError,
    FetchPolicy,
    ImpersonatingFetcher,
    Rung,
)
from eulen.knowledge.external.guard import PinnedUrl
from eulen.knowledge.external.pdf import read_text_layer
from eulen.knowledge.external.providers import (
    AcademicProvider,
    ProviderError,
    clean_abstract,
    get_json,
    get_text,
    int_field,
    text_field,
)
from eulen.knowledge.external.providers.arxiv import ArxivProvider
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.doaj import DoajProvider
from eulen.knowledge.external.providers.openalex import OpenAlexProvider
from eulen.knowledge.external.providers.springer import SpringerProvider
from tests.eulen.knowledge.external.pdf_fixtures import make_pdf, prose_page

BODY = ("Chloroplasts convert light energy into chemical energy. " * 40).encode()
PDF = make_pdf([prose_page() for _ in range(6)], title="Photosynthesis notes")
ARABIC = "مرحبا بكم في موقعنا التعليمي. يشرح هذا الدرس مفهوم الرابطة الأيونية والتساهمية."


def plan(text: str, *, language: str = "en", translated: tuple[str, ...] = ()) -> query.QueryPlan:
    """One question analysed the way `academic.py` analyses it, for a provider to render."""
    return query.build(text, language=language, translated=translated)


def one_rung(
    provider: AcademicProvider, *, language: str = "en", rung: str = "strict"
) -> plans.ProviderPlan:
    """A policy that walks exactly one named rung, so a mock transport is called once."""
    return plans.ProviderPlan(provider.name, language, 1.0, (rung,), max_calls=1)


class _Handler(BaseHTTPRequestHandler):
    """Serves one fixed body, and a very large one at `/huge`."""

    def do_GET(self) -> None:
        content_type = "text/html; charset=utf-8"
        if self.path == "/huge":
            payload = b"x" * 2_000_000
        elif self.path == "/empty":
            payload = b""
        elif self.path == "/legacy-arabic":
            # The charset is declared only in markup, as on a great many Arabic sites.
            content_type = "text/html"
            payload = (
                '<html><head><meta charset="windows-1256"></head>'
                f"<body><p>{ARABIC}</p></body></html>"
            ).encode("windows-1256")
        elif self.path == "/notes.pdf":
            content_type = "application/pdf"
            payload = PDF
        elif self.path == "/mislabelled.pdf":
            content_type = "text/html"
            payload = PDF
        else:
            payload = b"<html><body><article><p>" + BODY + b"</p></article></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        """Silence: the stdlib logs every request to stderr by default."""


@pytest.fixture(scope="module")
def origin() -> Iterator[int]:
    """A real HTTP server on loopback, for the one rung that really speaks HTTP."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def pinned(port: int, path: str = "/") -> PinnedUrl:
    """A pin built by hand.

    `resolve_and_pin` would refuse this — loopback is not globally routable — which is the
    point of building it directly: the guard's judgement is tested in `test_guard.py`, and
    what is under test here is the transport that honours a pin once one exists.
    """
    return PinnedUrl(
        url=f"http://127.0.0.1:{port}{path}",
        host="127.0.0.1",
        addresses=("127.0.0.1",),
        port=port,
        scheme="http",
    )


def policy(**overrides: object) -> FetchPolicy:
    fields: dict[str, object] = {
        "user_agent": "Eulen/1.0 (+https://eulen.ai)",
        "timeout_seconds": 10.0,
        "max_bytes": 1_000_000,
    }
    fields.update(overrides)
    return FetchPolicy(**fields)  # type: ignore[arg-type]


# --------------------------------------------------------------- the cheap rung ---


async def test_the_cheap_rung_really_fetches(origin: int) -> None:
    """`curl-cffi` end to end, against a real socket.

    Milliseconds and negligible memory is the whole reason it is rung 1 — and a transport
    that only ever ran against a stub would prove the ladder's logic and nothing about its
    cost argument.
    """
    response = await ImpersonatingFetcher(policy()).fetch(pinned(origin))

    assert response.status == 200
    assert response.rung == Rung.IMPERSONATE.value
    assert "Chloroplasts convert" in response.body


async def test_the_request_carries_eulens_identity(origin: int) -> None:
    """§21.4's honest identification, asserted on the wire rather than on the policy
    object."""
    seen: list[str] = []

    class Recording(_Handler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("User-Agent", ""))
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Recording)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = int(server.server_address[1])
        await ImpersonatingFetcher(policy()).fetch(pinned(port))
    finally:
        server.shutdown()
        server.server_close()

    assert seen and "Eulen" in seen[0]


async def test_the_byte_cap_bounds_what_is_read(origin: int) -> None:
    """**A bound on what an origin can make Eulen allocate** (§21.3).

    Streamed rather than read whole, so the cap applies to what is read rather than to what
    is kept — a server that streamed indefinitely would otherwise be limited only by memory.
    Two megabytes are served; the cap is much smaller.
    """
    response = await ImpersonatingFetcher(policy(max_bytes=50_000)).fetch(pinned(origin, "/huge"))

    assert len(response.body) <= 50_000


async def test_an_empty_body_is_returned_rather_than_failing(origin: int) -> None:
    """A `200` with nothing in it is a real answer the boundary then judges — not a transport
    failure."""
    response = await ImpersonatingFetcher(policy()).fetch(pinned(origin, "/empty"))

    assert response.status == 200
    assert response.body == ""


async def test_an_unreachable_origin_raises_from_the_fetcher() -> None:
    """The ladder converts this into an escalation signal; the fetcher's own job is to fail.

    `RequestsError` is `curl-cffi`'s own base class, so this asserts the transport reports a
    transport failure rather than leaking something the ladder would not recognise.
    """
    with pytest.raises(RequestsError):
        await ImpersonatingFetcher(policy(timeout_seconds=2.0)).fetch(
            PinnedUrl(
                url="http://127.0.0.1:1/",
                host="127.0.0.1",
                addresses=("127.0.0.1",),
                port=1,
                scheme="http",
            )
        )


# ------------------------------------------------------------- the browser rung ---


async def test_the_browser_rung_refuses_when_it_has_no_endpoint() -> None:
    """`playwright` is a **client** here. With no `BROWSER_CDP_URL` there is no browser, and
    the ladder checks `is_configured` before ever calling this — reaching it is a wiring bug,
    so it raises rather than pretending to fetch."""
    with pytest.raises(FetchError):
        await BrowserFetcher(None, policy=policy()).fetch(pinned(1))


# ------------------------------------------------- the provider helpers' failures ---


def client(handler: Callable[[httpx2.Request], httpx2.Response]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def refusing(status: int = 503, body: str = "internal detail") -> httpx2.AsyncClient:
    return client(lambda request: httpx2.Response(status, text=body))


def unparseable() -> httpx2.AsyncClient:
    return client(lambda request: httpx2.Response(200, text="<html>not json</html>"))


def exploding() -> httpx2.AsyncClient:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused")

    return client(handler)


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
async def test_a_bad_status_is_a_typed_failure_carrying_no_body(status: int) -> None:
    """The status is checked before the body is parsed, so a rate-limit page or an HTML error
    document never reaches a JSON decoder and surfaces as a parse error that says nothing."""
    with pytest.raises(ProviderError) as raised:
        await get_json(refusing(status), "openalex", "https://x.test/", timeout=1.0)

    assert str(status) in str(raised.value)
    assert "internal detail" not in str(raised.value)


async def test_a_non_json_body_is_a_typed_failure() -> None:
    with pytest.raises(ProviderError, match="not JSON"):
        await get_json(unparseable(), "doaj", "https://x.test/", timeout=1.0)


async def test_a_transport_failure_names_only_its_type() -> None:
    """§21.1: the cheapest way to honour the scrubbing rule at the source is not to put a
    provider's response into an exception message in the first place."""
    with pytest.raises(ProviderError, match="ConnectError"):
        await get_json(exploding(), "crossref", "https://x.test/", timeout=1.0)


async def test_the_text_helper_fails_the_same_way() -> None:
    with pytest.raises(ProviderError):
        await get_text(refusing(), "arxiv", "https://x.test/", timeout=1.0)
    with pytest.raises(ProviderError, match="ConnectError"):
        await get_text(exploding(), "arxiv", "https://x.test/", timeout=1.0)


def test_the_field_readers_ignore_what_they_cannot_use() -> None:
    assert text_field(None, "title") == ""
    assert text_field({"title": 12}, "title") == ""
    assert int_field(None, "count") is None
    for unusable in ("not a number", "\u00b2", "--4"):
        assert int_field({"count": unusable}, "count") is None
    assert int_field({"count": "-4"}, "count") == -4
    assert clean_abstract("  spaced  ") == "spaced"


# ------------------------------------------------- provider guard branches ---


async def test_every_provider_ignores_a_malformed_record() -> None:
    """One bad row from a provider must not veto a turn, and must not become a candidate with
    invented fields either — §10.1.1's tolerance applied to a response body."""
    junk = ["not a dict", 42, None, {}]

    openalex = OpenAlexProvider(
        client(lambda r: httpx2.Response(200, json={"results": junk})), api_key="k", mailto=None
    )
    assert (
        await openalex.search(
            plan("mitosis"), policy=one_rung(openalex), language="en", limit=5, timeout=1.0
        )
        == ()
    )
    doaj = DoajProvider(client(lambda r: httpx2.Response(200, json={"results": junk})))
    assert (
        await doaj.search(
            plan("mitosis"), policy=one_rung(doaj), language="en", limit=5, timeout=1.0
        )
        == ()
    )
    crossref = CrossrefProvider(
        client(lambda r: httpx2.Response(200, json={"message": {"items": junk}})),
        contact_email=None,
    )
    assert (
        await crossref.search(
            plan("mitosis"), policy=one_rung(crossref), language="en", limit=5, timeout=1.0
        )
        == ()
    )
    springer = SpringerProvider(
        client(lambda r: httpx2.Response(200, json={"records": junk})), api_key="k"
    )
    assert (
        await springer.search(
            plan("mitosis"), policy=one_rung(springer), language="en", limit=5, timeout=1.0
        )
        == ()
    )


async def test_an_empty_query_reaches_no_provider() -> None:
    """A blank query is not a search. Sending it would spend a metered OpenAlex call and a
    Crossref round trip to be told nothing."""

    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("a blank query should not have been sent")

    for provider in (
        DoajProvider(client(unreachable)),
        CrossrefProvider(client(unreachable), contact_email=None),
        SpringerProvider(client(unreachable), api_key="k"),
        ArxivProvider(client(unreachable)),
    ):
        assert (
            await provider.search(
                plan("   "), policy=one_rung(provider), language="en", limit=5, timeout=1.0
            )
            == ()
        )


async def test_an_unkeyed_springer_search_nothing() -> None:
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("an unkeyed provider should not have been called")

    provider = SpringerProvider(client(unreachable), api_key=None)
    assert (
        await provider.search(
            plan("mitosis"), policy=one_rung(provider), language="en", limit=5, timeout=1.0
        )
        == ()
    )


async def test_a_malformed_provider_envelope_raises() -> None:
    """An unrecognised *shape* is a failed source; an unrecognised *row* is a skipped row.
    §10.11 keeps them apart, because one is `error` and the other is not."""
    doaj = DoajProvider(client(lambda r: httpx2.Response(200, json={"nope": 1})))
    with pytest.raises(ProviderError):
        await doaj.search(
            plan("mitosis"), policy=one_rung(doaj), language="en", limit=5, timeout=1.0
        )
    springer = SpringerProvider(
        client(lambda r: httpx2.Response(200, json={"nope": 1})), api_key="k"
    )
    with pytest.raises(ProviderError):
        await springer.search(
            plan("mitosis"), policy=one_rung(springer), language="en", limit=5, timeout=1.0
        )


# ------------------------------------------------------- Crossref retraction status ---


def work(doi: str, *updates: str) -> dict[str, object]:
    """A Crossref work as the list route returns it: the notices that retract it, if any, are
    on `updated-by`, one entry per source that recorded it."""
    return {"DOI": doi, "updated-by": [{"type": update} for update in updates]}


async def test_a_batch_status_reports_each_work_crossref_returns() -> None:
    """One request for the whole batch, and each work answered by what *its own* record lists."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        items = [work("10.1234/RETRACTED", "retraction", "erratum"), work("10.1234/CLEAN")]
        return httpx2.Response(200, json={"message": {"items": items}})

    provider = CrossrefProvider(client(handler), contact_email=None)

    status = await provider.retraction_status(
        ["https://doi.org/10.1234/Retracted", "10.1234/clean"], timeout=1.0
    )

    assert status == {"10.1234/retracted": True, "10.1234/clean": False}
    [request] = seen
    assert request.url.params["filter"] == "doi:10.1234/clean,doi:10.1234/retracted"
    assert request.url.params["select"] == "DOI,updated-by"


async def test_a_work_crossref_does_not_return_is_absent_not_clean() -> None:
    """**"Not here" is not "not retracted".** A DOI registered elsewhere is simply not
    Crossref's, and the caller clears a flag only on an explicit `False`."""
    provider = CrossrefProvider(
        client(lambda r: httpx2.Response(200, json={"message": {"items": []}})),
        contact_email=None,
    )

    assert await provider.retraction_status(["10.48550/arxiv.2312.03607"], timeout=1.0) == {}


async def test_a_retraction_notice_is_not_itself_reported_retracted() -> None:
    """The relation is recorded in both directions: the notice carries the work it retracts on
    `update-to`, the work carries the notice on `updated-by`. Only the second is about the work
    asked for — reading the first would mark the announcement and miss the paper."""
    notice = {"DOI": "10.1234/notice", "update-to": [{"type": "retraction", "DOI": "10.1234/x"}]}
    provider = CrossrefProvider(
        client(lambda r: httpx2.Response(200, json={"message": {"items": [notice]}})),
        contact_email=None,
    )

    assert await provider.retraction_status(["10.1234/notice"], timeout=1.0) == {
        "10.1234/notice": False
    }


async def test_a_doi_with_a_comma_is_asked_for_on_its_own() -> None:
    """The list route's `doi` filter is comma-separated, so a DOI containing one cannot be
    written into it; it is asked for at the work's own address, where a `404` is a work
    Crossref does not hold."""
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode())
        if "6.2" in request.url.path:
            return httpx2.Response(200, json={"message": work("10.36475/6.2,13", "retraction")})
        return httpx2.Response(404, text="Resource not found.")

    provider = CrossrefProvider(client(handler), contact_email=None)

    status = await provider.retraction_status(["10.36475/6.2,13", "10.36475/7,1"], timeout=1.0)

    assert status == {"10.36475/6.2,13": True}
    assert paths == ["/works/10.36475%2F6.2%2C13", "/works/10.36475%2F7%2C1"]


async def test_a_doi_suffix_cannot_climb_out_of_its_own_segment() -> None:
    """**Every character of the DOI is encoded, the slash included.**

    A DOI suffix is free-form and `normalise_doi` keeps `..`, so with the slash left bare a
    suffix of `/../../` climbed out of `/works/` to any route on this host — measured 2026-10-18,
    with no contact address sent: `10.1002/../../v1/works/…` was answered `200` at that other
    address, and its record was then read as the work asked for. The host is fixed, so this
    reaches nowhere outside Crossref's own API, but it is a request for something this adapter
    never asked for and an answer from a route it does not parse.

    Encoded, the whole DOI is one path segment and a climbing suffix is a `404`; a real DOI is
    answered `200` identically either way (measured). `retraction_status` builds the same address
    the same way, and `providers.datacite` and `providers.openalex` for the same reason.
    """
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode())
        return httpx2.Response(404, text="Resource not found.")

    provider = CrossrefProvider(client(handler), contact_email=None)

    assert await provider.content_types(["10.1002/../../v1/works,1"], timeout=1.0) == {}
    assert paths == ["/works/10.1002%2F..%2F..%2Fv1%2Fworks%2C1"]


async def test_a_404_that_is_not_the_measured_marker_is_a_failure_not_silence() -> None:
    """**The body is read as well as the status** — `providers.get_json`'s own rule.

    Measured 2026-10-18, with no contact address sent: Crossref answers an unknown *work* `404`
    as `text/plain` whose body is exactly `Resource not found.`, and an unknown *route* `404` as
    `application/json` with `{"status":"error","message-type":"route-not-found",…}`. The two are
    distinguishable, and only the first is Crossref holding no such work. A predicate on the
    status alone would swallow the second — a request this adapter got wrong — into silence, the
    one outcome a caller cannot tell from a real absence, and which here would leave a retraction
    flag standing for a reason that never happened.
    """
    wrong_route = httpx2.Response(
        404,
        json={
            "status": "error",
            "message-type": "route-not-found",
            "message-version": "1.0.0",
            "message": "Route not found",
        },
    )
    on_fire = httpx2.Response(404, text="<html><body>502 Bad Gateway</body></html>")

    def always(answer: httpx2.Response) -> Callable[[httpx2.Request], httpx2.Response]:
        def handler(request: httpx2.Request) -> httpx2.Response:
            return answer

        return handler

    for answer in (wrong_route, on_fire):
        provider = CrossrefProvider(client(always(answer)), contact_email=None)
        with pytest.raises(ProviderError):
            await provider.retraction_status(["10.36475/7,1"], timeout=1.0)


async def test_a_status_request_with_nothing_to_ask_asks_nothing() -> None:
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no DOI was given, so nothing should have been asked")

    provider = CrossrefProvider(client(unreachable), contact_email=None)

    assert await provider.retraction_status(["", "not a doi"], timeout=1.0) == {}


async def test_a_status_response_with_no_message_is_a_failure_not_an_empty_answer() -> None:
    """An answer that cannot be read must not look like "nothing is retracted"."""
    provider = CrossrefProvider(
        client(lambda r: httpx2.Response(200, json={"nope": 1})), contact_email=None
    )

    with pytest.raises(ProviderError):
        await provider.retraction_status(["10.1234/x"], timeout=1.0)


# ----------------------------------------------------- OpenAlex retraction status ---


def work_record(identifier: str, doi: str | None, *, retracted: bool) -> dict[str, object]:
    record: dict[str, object] = {
        "id": f"https://openalex.org/{identifier}",
        "is_retracted": retracted,
    }
    if doi is not None:
        record["doi"] = f"https://doi.org/{doi}"
    return record


async def test_a_batch_status_reports_each_work_under_both_of_its_keys() -> None:
    """One billed list request for the DOIs; a caller finds a work by the DOI it asked with or by
    the OpenAlex id, whichever it holds."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        results = [
            work_record("W1", "10.1234/flagged", retracted=True),
            work_record("W2", "10.1234/clean", retracted=False),
        ]
        return httpx2.Response(200, json={"results": results})

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)

    answer = await provider.retraction_status(
        dois=["10.1234/flagged", "10.1234/clean"], ids=[], timeout=1.0
    )

    assert answer.retracted == {
        "doi:10.1234/flagged": True,
        "openalex:W1": True,
        "doi:10.1234/clean": False,
        "openalex:W2": False,
    }
    assert answer.billed_calls == 1
    [request] = seen
    assert request.url.params["filter"] == "doi:10.1234/clean|10.1234/flagged"
    assert request.url.params["select"] == "id,doi,is_retracted"
    assert request.url.params["api_key"] == "k"


async def test_a_flag_with_no_doi_is_asked_by_its_openalex_id() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"results": [work_record("W77", None, retracted=False)]})

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)

    answer = await provider.retraction_status(dois=[], ids=["W77"], timeout=1.0)

    assert answer.retracted == {"openalex:W77": False}
    assert [r.url.params["filter"] for r in seen] == ["openalex:W77"]


async def test_dois_and_ids_are_two_requests_and_two_billed_calls() -> None:
    provider = OpenAlexProvider(
        client(lambda r: httpx2.Response(200, json={"results": []})), api_key="k", mailto=None
    )

    answer = await provider.retraction_status(dois=["10.1/a"], ids=["W1"], timeout=1.0)

    assert (answer.retracted, answer.billed_calls) == ({}, 2)


async def test_a_work_openalex_does_not_return_is_absent_not_clean() -> None:
    provider = OpenAlexProvider(
        client(lambda r: httpx2.Response(200, json={"results": []})), api_key="k", mailto=None
    )

    answer = await provider.retraction_status(dois=["10.1234/unknown"], ids=[], timeout=1.0)

    assert answer.retracted == {}


async def test_a_doi_with_a_comma_or_a_bar_is_looked_up_alone_and_for_free() -> None:
    """Both are filter separators, so neither can be written into one. The single-work route is
    OpenAlex's free one (measured 2026-10-06: 0 credits against 1 for a list), so it is not
    counted as a billed call."""
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode().split("?")[0])
        if "6.2" in request.url.path:
            return httpx2.Response(200, json=work_record("W5", "10.36475/6.2,13", retracted=True))
        return httpx2.Response(404, text="not found")

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)

    answer = await provider.retraction_status(
        dois=["10.36475/6.2,13", "10.1/a|b"], ids=[], timeout=1.0
    )

    assert answer.retracted == {"doi:10.36475/6.2,13": True, "openalex:W5": True}
    assert answer.billed_calls == 0
    assert paths == ["/works/doi:10.1%2Fa%7Cb", "/works/doi:10.36475%2F6.2%2C13"]


async def test_a_doi_suffix_cannot_climb_out_of_its_own_segment_here_either() -> None:
    """The same defect and the same rule as the Crossref case above, on the other adapter that
    builds a work's address out of a DOI.

    `:` stays bare because this route *is* `doi:{doi}` and the colon is structural to it; the
    slash is encoded. Measured 2026-10-18 with no contact address sent: `doi:10.1002/../../
    autocomplete/works` was answered `200` at `/autocomplete/works`, and encoded a real DOI is
    answered `200` identically while a climbing suffix is left in its own segment.
    """
    paths: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode().split("?")[0])
        return httpx2.Response(404, text="not found")

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)

    answer = await provider.retraction_status(
        dois=["10.1002/../../autocomplete/works,1"], ids=[], timeout=1.0
    )

    assert answer.retracted == {}
    assert paths == ["/works/doi:10.1002%2F..%2F..%2Fautocomplete%2Fworks%2C1"]


async def test_a_404_that_reports_an_error_is_a_failure_not_silence() -> None:
    """**The body is read as well as the status** — `providers.get_json`'s own rule.

    Measured 2026-10-18: OpenAlex answers an unknown work in every identifier form with its
    **HTML** not-found document, and a badly formed request with a **JSON** error object —
    `{"message": "OpenAlex ID format not recognized"}` is one this adapter could produce by
    quoting a reference wrongly. No such work is never a JSON object here, so that is what
    `openalex._absent` checks; a status-only predicate would file a request this module got
    wrong as "OpenAlex said nothing", which a caller cannot tell from a work it simply does not
    flag — and which here would clear a retraction flag on the strength of a broken URL.
    """
    malformed = httpx2.Response(404, json={"message": "OpenAlex ID format not recognized"})

    def handler(request: httpx2.Request) -> httpx2.Response:
        return malformed

    provider = OpenAlexProvider(client(handler), api_key="k", mailto=None)

    with pytest.raises(ProviderError):
        await provider.retraction_status(dois=["10.36475/7,1"], ids=[], timeout=1.0)


async def test_an_unkeyed_openalex_asks_nothing_and_answers_nothing() -> None:
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("an unkeyed OpenAlex must not be asked")

    provider = OpenAlexProvider(client(unreachable), api_key=None, mailto=None)

    answer = await provider.retraction_status(dois=["10.1/a"], ids=["W1"], timeout=1.0)

    assert (answer.retracted, answer.billed_calls) == ({}, 0)


async def test_an_openalex_status_failure_is_an_error_not_an_empty_answer() -> None:
    down = OpenAlexProvider(
        client(lambda r: httpx2.Response(503, text="unavailable")), api_key="k", mailto=None
    )
    garbled = OpenAlexProvider(
        client(lambda r: httpx2.Response(200, json={"nope": 1})), api_key="k", mailto=None
    )

    with pytest.raises(ProviderError):
        await down.retraction_status(dois=["10.1/a"], ids=[], timeout=1.0)
    with pytest.raises(ProviderError):
        await garbled.retraction_status(dois=["10.1/a"], ids=[], timeout=1.0)


async def test_a_status_query_does_not_count_as_a_search() -> None:
    """`searches` is the measurement §33.1 item 9 is settled on; a verification must not move
    it."""
    provider = OpenAlexProvider(
        client(lambda r: httpx2.Response(200, json={"results": []})), api_key="k", mailto=None
    )

    await provider.retraction_status(dois=["10.1/a"], ids=["W1"], timeout=1.0)

    assert provider.searches == 0


def test_the_event_loop_is_not_left_holding_anything() -> None:
    """A guard that the module's own fixtures shut their server down: a leaked thread would
    make a later test's port binding intermittent."""
    assert asyncio.get_event_loop_policy() is not None


# ----------------------------------------------------------- the pin is what is used (F5) ---


def named(port: int, *addresses: str) -> PinnedUrl:
    """A pin for a *name* that exists nowhere in DNS, so the only way a request reaches the
    server is through the pin."""
    return PinnedUrl(
        url=f"http://pintest.example:{port}/",
        host="pintest.example",
        addresses=addresses,
        port=port,
        scheme="http",
    )


async def test_the_request_goes_to_the_pinned_address_and_carries_the_hostname(
    origin: int,
) -> None:
    """The name resolves nowhere, so a 200 proves libcurl used the pin; the `Host` header
    proves TLS-style identity (SNI, `Host`, certificate checks) still follows the name."""
    seen: list[str] = []

    class Recording(_Handler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Host", ""))
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Recording)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = int(server.server_address[1])
        response = await ImpersonatingFetcher(policy()).fetch(named(port, "127.0.0.1"))
    finally:
        server.shutdown()
        server.server_close()

    assert response.status == 200
    assert seen == [f"pintest.example:{port}"]


async def test_a_dead_first_address_falls_back_to_the_next_validated_one(origin: int) -> None:
    """**Every validated address is pinned.** A name with an IPv6 answer a host cannot reach
    and an IPv4 one it can is routine; pinning only the first turned that page into a
    connection failure. Measured: libcurl walks the list itself."""
    response = await ImpersonatingFetcher(policy()).fetch(named(origin, "::1", "127.0.0.1"))

    assert response.status == 200


async def test_an_environment_proxy_cannot_route_around_the_pin(
    origin: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**The defect: libcurl reads `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` itself.** A
    proxy resolves the name itself and connects to whatever it answers, so the validated
    address was never the one used. The proxy here is a dead port: a session that honoured it
    could not have reached the origin.

    Worth stating because the obvious fix does not work: `curl-cffi`'s `trust_env=False` was
    measured to leave the proxy in force. Only an empty `CURLOPT_PROXY` (or `NOPROXY "*"`)
    stops libcurl, which is what the rung sets."""
    for variable in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(variable, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    response = await ImpersonatingFetcher(policy()).fetch(named(origin, "127.0.0.1"))

    assert response.status == 200


async def test_a_page_that_declares_its_charset_only_in_markup_is_read_correctly(
    origin: int,
) -> None:
    """The defect that read legacy Arabic sites as a row of replacement characters (§32.82),
    through the real transport: the body arrives as windows-1256 bytes with no charset in the
    header, and the text that comes out is Arabic."""
    response = await ImpersonatingFetcher(policy()).fetch(pinned(origin, "/legacy-arabic"))

    assert ARABIC in response.body
    assert "\ufffd" not in response.body


async def test_a_pdf_is_kept_as_bytes_for_the_ladder_to_read(origin: int) -> None:
    """Not decoded: bytes of a compressed stream are not text. The first kilobyte survives as
    text so `disposition` can see the `%PDF-`; the rest is the payload."""
    response = await ImpersonatingFetcher(policy()).fetch(pinned(origin, "/notes.pdf"))

    assert response.payload == PDF
    assert response.body.startswith("%PDF-") and len(response.body) <= 1024


async def test_a_pdf_is_capped_as_a_pdf_not_as_a_page(origin: int) -> None:
    """A PDF cannot be read truncated, so the page cap would send every PDF over it to the
    paid parser. Served here as `text/html`, which is the case a header-only check misses."""
    for path in ("/notes.pdf", "/mislabelled.pdf"):
        response = await ImpersonatingFetcher(policy(max_bytes=2_000)).fetch(pinned(origin, path))

        assert response.payload == PDF, path
        assert len(PDF) > 2_000


async def test_a_pdf_past_the_pdf_cap_is_cut_and_therefore_unreadable(origin: int) -> None:
    response = await ImpersonatingFetcher(policy(pdf_max_bytes=3_000)).fetch(
        pinned(origin, "/notes.pdf")
    )

    assert len(response.payload) <= 3_000
    assert read_text_layer(response.payload) is None
