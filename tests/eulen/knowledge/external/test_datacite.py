"""DataCite's content-type records (§22.4's record rung), one request shape at a time.

Exercised against `httpx2.MockTransport`, following `test_providers.py`: what this module owns is
*how a response shape becomes a type lookup* and *which request it makes to get one*, and a live
call would test a third party's uptime. The fixtures are the measured shapes of the real API
(2026-10-18) — see `providers/datacite.py` for what each one was measured to be.

**Four of these cases exist because a sibling adapter's shape would have been wrong here.**
`filter[doi]=` is silently ignored by DataCite and is asserted absent; there is no multi-DOI
route and batching is asserted to go through the `OR` expression; the single-record `404` is a
measured JSON:API envelope and is asserted to mean *empty answer*; and an HTML body under that
same status is asserted to raise, which is the whole of `get_json`'s `empty_when` rule and the
one thing a status-only predicate would get wrong.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import quote

import httpx2
import pytest

from eulen.knowledge.external.providers import ProviderError
from eulen.knowledge.external.providers.datacite import (
    DOIS_ENDPOINT,
    MAX_QUERY_DOIS,
    NAME,
    DataCiteProvider,
    DataCiteTypes,
)

Handler = Callable[[httpx2.Request], httpx2.Response]


def client(handler: Handler) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def recording(payload: object, *, status: int = 200) -> tuple[Handler, list[httpx2.Request]]:
    """A handler that answers `payload` and hands the requests back for inspection."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(status, json=payload)

    return handler, seen


NOT_FOUND: dict[str, object] = {
    "errors": [{"status": "404", "title": "The resource you are looking for doesn't exist."}]
}
"""The body DataCite answers with, measured 2026-10-18 for an unknown DOI *and* for an unknown
route. `providers/datacite._absent` accepts exactly this shape and nothing else."""

SINGLE_FETCH_DOI = "10.5281/zenodo.1,2"
"""A DOI that cannot go into a query clause — the comma is meaningful in an `OR` expression.

Such a DOI is the only kind asked for at `GET /dois/{doi}`, and that is the **only** route on
which a `404` is something this adapter interprets: a list query that matches nothing is an
empty page, never a `404`. Every case below about what a `404` means therefore asks about this
DOI — a normal one would take the batch route and turn the fixture into a test of the wrong
thing."""


def record(doi: str, general: str | None = None, specific: str | None = None) -> dict[str, object]:
    """One list-route entry, as DataCite spells it under `fields[dois]=doi,types`."""
    return {
        "id": doi,
        "attributes": {
            "doi": doi,
            "types": {
                "resourceTypeGeneral": general,
                "resourceType": specific,
            },
        },
    }


def page(*entries: object) -> dict[str, object]:
    """A list-route page. Entries are typed `object` rather than `dict` on purpose: one case
    sends deliberately malformed entries, which is what the response is asserted to survive."""
    return {"data": list(entries), "meta": {"total": len(entries)}}


# ----------------------------------------------------------------------- identity


def test_the_provider_names_itself_and_needs_no_configuration() -> None:
    """DataCite is free and keyless, so there is no credential that could lapse and cool it."""
    provider = DataCiteProvider(client(lambda request: httpx2.Response(200, json=page())))

    assert provider.name == NAME
    assert provider.available()


# ------------------------------------------------------------------------- batching


async def test_safe_dois_are_asked_for_in_one_request_as_one_expression() -> None:
    handler, seen = recording(page(record("10.5281/zenodo.23451666", "Preprint")))
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.23451666"], timeout=1.0)

    assert found == {"10.5281/zenodo.23451666": DataCiteTypes("Preprint", None)}
    assert len(seen) == 1
    assert str(seen[0].url).startswith(DOIS_ENDPOINT)
    assert seen[0].url.params["query"] == "doi:10.5281/zenodo.23451666"
    assert seen[0].url.params["page[size]"] == "1"


async def test_the_expression_ors_every_doi_and_asks_for_the_same_number_of_rows() -> None:
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))

    await provider.content_types(["10.5281/zenodo.1", "10.5194/acp-2019-10"], timeout=1.0)

    assert len(seen) == 1
    # Sorted, so the same set of DOIs always produces the same request and can be compared
    # across callers and across runs.
    assert seen[0].url.params["query"] == "doi:10.5194/acp-2019-10 OR doi:10.5281/zenodo.1"
    assert seen[0].url.params["page[size]"] == "2"


async def test_a_sparse_fieldset_keeps_the_answer_to_the_two_type_fields() -> None:
    """The full record is forty attributes and several kilobytes; this reads two."""
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))

    await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert seen[0].url.params["fields[dois]"] == "doi,types"


async def test_filter_doi_is_never_used() -> None:
    """`filter[doi]=` is *silently ignored* by DataCite — measured: it answered `total:
    139539665`, the whole corpus — so a request that used it would return a random sample of
    DataCite as if it were this DOI's type.
    """
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))

    await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert not any(name.startswith("filter") for name in seen[0].url.params)


async def test_more_dois_than_one_batch_splits_the_expression() -> None:
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))
    dois = [f"10.5281/zenodo.{number}" for number in range(MAX_QUERY_DOIS + 1)]

    await provider.content_types(dois, timeout=1.0)

    assert len(seen) == 2
    assert seen[0].url.params["page[size]"] == str(MAX_QUERY_DOIS)
    assert seen[1].url.params["page[size]"] == "1"


async def test_a_doi_whose_suffix_could_not_be_a_clause_is_asked_for_on_its_own() -> None:
    """A suffix may hold a comma, a quote or a space, each meaningful in a query expression.

    Such a DOI is batched nowhere: asked for at its own address, where the only outcomes are
    its record and a `404`. The whole DOI is percent-encoded, the slash included, so the route
    cannot split it and a suffix cannot climb out of its own segment — measured to answer `200`
    identically with the slash left bare, so nothing is lost by encoding it.
    """
    handler, seen = recording(
        {
            "data": {
                "attributes": {
                    "doi": SINGLE_FETCH_DOI,
                    "types": {"resourceTypeGeneral": "Preprint"},
                }
            }
        }
    )
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types([SINGLE_FETCH_DOI], timeout=1.0)

    assert found == {SINGLE_FETCH_DOI: DataCiteTypes("Preprint", None)}
    assert len(seen) == 1
    assert str(seen[0].url).startswith(f"{DOIS_ENDPOINT}/{quote(SINGLE_FETCH_DOI, safe='')}")
    # Nothing that could be read as a query expression went anywhere near this request.
    assert "query" not in seen[0].url.params


# ------------------------------------------------------------------ what is an answer


async def test_a_types_record_is_read_as_datacite_spelled_it() -> None:
    handler, _ = recording(page(record("10.5281/zenodo.1", "Preprint", "Article")))
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert found == {"10.5281/zenodo.1": DataCiteTypes("Preprint", "Article")}


async def test_an_empty_type_field_is_absent_rather_than_a_blank_type() -> None:
    """Zenodo sets only `resourceTypeGeneral` and leaves `resourceType` empty for every deposit.

    A blank string here is "the depositor named nothing", which is `None` — not a type that
    happens to be spelled with no characters, which `registrant_is_preprint` would then have
    to be asked about.
    """
    handler, _ = recording(page(record("10.5281/zenodo.1", "Preprint", "")))
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert found == {"10.5281/zenodo.1": DataCiteTypes("Preprint", None)}


async def test_a_record_with_no_types_block_carries_no_type_at_all() -> None:
    handler, _ = recording(
        page({"attributes": {"doi": "10.5281/zenodo.1"}}),
    )
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert found == {"10.5281/zenodo.1": DataCiteTypes(None, None)}


async def test_a_doi_the_response_omitted_is_absent_from_the_answer() -> None:
    """**Absence is not an answer** (`crossref.content_types` holds the same rule): a work
    DataCite did not speak about is left out, so the caller leaves its label as it was rather
    than reading the silence as "not a preprint".
    """
    handler, _ = recording(page())
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert found == {}


async def test_a_doi_is_matched_after_normalisation_so_case_and_spelling_cannot_hide_it() -> None:
    handler, _ = recording(page(record("10.5281/zenodo.1", "Preprint")))
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["DOI:10.5281/Zenodo.1"], timeout=1.0)

    assert found == {"10.5281/zenodo.1": DataCiteTypes("Preprint", None)}


async def test_an_entry_that_is_not_a_record_is_skipped_rather_than_read_as_a_type() -> None:
    handler, _ = recording(page("not a record", {"attributes": "also not"}))
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert found == {}


# ----------------------------------------------------------- what is a failure, not silence


async def test_the_measured_404_envelope_is_an_empty_answer() -> None:
    """A DOI DataCite does not hold — every Crossref-registered DOI among them — is a `404`.

    That is a *measurement*, not a failure: a work a registrant does not hold is a work it has
    said nothing about, and `get_json`'s `empty_when` exists for exactly this. Only the single
    record route can answer this way at all, which is why the DOI asked about is one that cannot
    go into a query clause.
    """
    handler, seen = recording(NOT_FOUND, status=404)
    provider = DataCiteProvider(client(handler))

    found = await provider.content_types([SINGLE_FETCH_DOI], timeout=1.0)

    assert found == {}
    assert len(seen) == 1


async def test_the_list_route_has_no_such_thing_as_an_empty_404() -> None:
    """The mirror of the case above, and the reason the two are not one code path.

    A batched query that matches nothing is an empty page. A `404` there is therefore not "no
    such work" — it is a route this adapter got wrong or a gateway that failed — and it raises
    rather than being read as silence. `content_types` puts `empty_when` on the single record
    route alone, and this is what would catch it if that ever moved.
    """
    handler, seen = recording(NOT_FOUND, status=404)
    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError):
        await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)

    assert "query" in seen[0].url.params


async def test_an_html_body_under_that_same_status_is_a_failure_rather_than_silence() -> None:
    """The rule `get_json` states: **the predicate must read the body as well as the status**.

    A status-only predicate would swallow a proxy's error page, a CDN's outage document or a
    wrong path into "the registrant said nothing" — the one outcome a caller cannot distinguish
    from a real silence, and which would quietly leave a preprint unlabelled. Only the measured
    JSON:API envelope is an empty answer; anything else raises.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, text="<html><body>502 Bad Gateway</body></html>")

    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError):
        await provider.content_types([SINGLE_FETCH_DOI], timeout=1.0)


async def test_a_404_whose_body_is_not_json_at_all_is_a_failure() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, text="Not Found")

    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError):
        await provider.content_types([SINGLE_FETCH_DOI], timeout=1.0)


async def test_a_404_envelope_from_an_unknown_route_is_also_read_as_empty() -> None:
    """Measured: DataCite answers an unknown DOI and an unknown *route* identically, so nothing
    here can tell them apart and nothing pretends to.

    What the body check does buy is recorded in `_absent`'s docstring and pinned here: the
    envelope alone is silence, so the failure modes above stay failures.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json=NOT_FOUND)

    provider = DataCiteProvider(client(handler))

    assert await provider.content_types([SINGLE_FETCH_DOI], timeout=1.0) == {}


async def test_a_response_with_no_data_block_is_a_failure() -> None:
    """A `200` that is not a list of records is a shape this adapter does not know, and is a
    failure to be recorded against the vendor — never an empty answer.
    """
    handler, _ = recording({"meta": {"total": 0}})
    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError, match="no data"):
        await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)


async def test_a_transport_failure_is_a_failure() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise OSError("connection refused")

    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError):
        await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)


async def test_a_non_4xx_5xx_failure_is_a_failure() -> None:
    handler, _ = recording({"errors": []}, status=500)
    provider = DataCiteProvider(client(handler))

    with pytest.raises(ProviderError):
        await provider.content_types(["10.5281/zenodo.1"], timeout=1.0)


# ------------------------------------------------------------------------- nothing to ask


async def test_an_empty_ask_makes_no_request() -> None:
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))

    assert await provider.content_types([], timeout=1.0) == {}
    assert seen == []


async def test_a_doi_that_normalises_to_nothing_is_not_asked_about() -> None:
    handler, seen = recording(page())
    provider = DataCiteProvider(client(handler))

    assert await provider.content_types(["not a doi", ""], timeout=1.0) == {}
    assert seen == []
