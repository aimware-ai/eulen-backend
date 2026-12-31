"""Asking the registrants what a work is (§22.4, §10.7) — the record rung, as network I/O.

**What is exercised is the *decision* this module owns, not either registrant's response
shape.** Those are pinned in `test_providers.py` and `test_datacite.py` against their own
`MockTransport` fixtures. Here both providers are real and their transport is faked, so the
cases are the ones only this module can get wrong: which identifiers are worth asking about,
which registrant is asked first, what happens when one answers and the other need not be
asked, and what silence looks like.

**The pacing gate is a stub, deliberately.** `ProviderPacer` is Redis-backed and its own
contract is exercised in `test_pacing.py`, which is CI-only. What this module does with a
pacing answer is a pure branch — allowed makes the request, refused skips it — and a stub
carries that branch without a broker. The two cases that matter are asserted as behaviour:
a refusal produces no request, and a provider that raises degrades to no answer rather than
into a turn or an import.

**Every case here is offline and free.** This rung is the one that costs a request, so its
regressions are the ones that would spend money or a latency budget to find in production.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, ClassVar, cast

import httpx2

from eulen.knowledge.external.pacing import PacingDecision, ProviderPacer
from eulen.knowledge.external.preprint_resolution import (
    MAXIMUM_BATCHES,
    RESOLVE_BATCH,
    PreprintResolver,
)
from eulen.knowledge.external.providers.crossref import NAME as CROSSREF
from eulen.knowledge.external.providers.crossref import CrossrefProvider
from eulen.knowledge.external.providers.datacite import NAME as DATACITE
from eulen.knowledge.external.providers.datacite import DataCiteProvider

Handler = Callable[[httpx2.Request], httpx2.Response]


class StubPacer:
    """A pacing gate that answers without a broker.

    `ProviderPacer`'s own contract — leases, cooldowns, the spend fuse — is Redis state and
    is exercised in `test_pacing.py`. What `PreprintResolver` does with an answer is one
    branch, and this stub exists to carry it: `allowed` decides whether the request is made,
    and `asked` records which vendors were consulted.
    """

    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.asked: list[str] = []

    @asynccontextmanager
    async def reserve(
        self,
        vendor: str,
        *,
        timeout_seconds: float,
        background: bool = False,
        authenticated: bool = False,
        credit_hold: int = 0,
    ) -> AsyncIterator[PacingDecision]:
        self.asked.append(vendor)
        yield PacingDecision(allowed=self.allowed)


def resolver(
    handler: Handler, *, allowed: bool = True
) -> tuple[PreprintResolver, StubPacer, list[httpx2.Request]]:
    """A resolver over one shared fake transport, with the requests it makes handed back.

    Both providers share the client, as `build_knowledge_runtime` builds them — so the
    request log is one list and a test can see the order the two registrants were asked in.
    """
    seen: list[httpx2.Request] = []

    def recording(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(recording))
    pacer = StubPacer(allowed=allowed)
    return (
        PreprintResolver(
            crossref=CrossrefProvider(client, contact_email=None),
            datacite=DataCiteProvider(client),
            pacer=cast(ProviderPacer, pacer),
        ),
        pacer,
        seen,
    )


def crossref_only(
    declared: dict[str, str],
) -> Handler:
    """A transport where Crossref answers `doi → type` and DataCite holds nothing.

    Crossref is asked at `/works` with a comma-separated `filter`; DataCite at `/dois`.
    Anything else is a request no caller here should have made, and fails the test rather
    than being quietly answered.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host.endswith("crossref.org"):
            return httpx2.Response(
                200,
                json={
                    "message": {
                        "items": [{"DOI": doi, "type": kind} for doi, kind in declared.items()]
                    }
                },
            )
        return httpx2.Response(200, json={"data": [], "meta": {"total": 0}})

    return handler


def datacite_only(
    declared: dict[str, tuple[str | None, str | None]],
) -> Handler:
    """A transport where Crossref holds nothing and DataCite answers `doi → (general, specific)`.

    The empty Crossref answer is what sends this module to the second registrant — the whole
    reason the second one exists, since a Zenodo deposit is not in Crossref at all.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host.endswith("datacite.org"):
            return httpx2.Response(
                200,
                json={
                    "data": [
                        {
                            "attributes": {
                                "doi": doi,
                                "types": {
                                    "resourceTypeGeneral": general,
                                    "resourceType": specific,
                                },
                            }
                        }
                        for doi, (general, specific) in declared.items()
                    ],
                    "meta": {"total": len(declared)},
                },
            )
        return httpx2.Response(200, json={"message": {"items": []}})

    return handler


def crossref_declares(kind: str) -> Handler:
    """A transport where Crossref files *every* work it is asked about as `kind`.

    For the cases that are about how much is asked rather than about what came back: because
    Crossref answers every DOI, DataCite is never consulted and the request count is exactly
    the batch count — which is what makes `len(seen)` an assertion about batching alone.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "crossref" in request.url.host:
            asked = request.url.params["filter"].split(",")
            return httpx2.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {"DOI": item.removeprefix("doi:"), "type": kind} for item in asked
                        ]
                    }
                },
            )
        return httpx2.Response(200, json={"data": [], "meta": {"total": 0}})

    return handler


def hosts(seen: Sequence[httpx2.Request]) -> list[str]:
    return ["crossref" if "crossref" in request.url.host else "datacite" for request in seen]


# ------------------------------------------------------------- what is worth asking about


async def test_a_work_the_venue_rung_already_decided_never_reaches_the_network() -> None:
    """SSRN and arXiv are preprints by *where* they were posted, and their registrants file
    them `journal-article` and `Text`/`Article`. Asking about them would spend a request to
    learn something that cannot change the label — and, if the record rung were allowed to
    answer alone, would strip the label from the two largest preprint servers.
    """
    study, pacer, seen = resolver(crossref_only({"10.2139/ssrn.1234567": "journal-article"}))

    answered = await study.resolve(
        [
            "doi:10.2139/ssrn.1234567",
            "doi:10.48550/arxiv.2312.03607",
            "doi:10.1101/2024.03.01.123456",
        ]
    )

    assert answered == {}
    assert seen == []
    assert pacer.asked == []


async def test_an_identifier_no_registrant_indexes_is_not_asked_about() -> None:
    """An `openalex:…`, a `url:…` or a bare DOI-without-scheme is a work Eulen found some
    other way; neither registrant holds a record under it and a request could only come back
    empty. A blank identifier is not an identifier at all.
    """
    study, _pacer, seen = resolver(crossref_only({}))

    answered = await study.resolve(
        ["openalex:W2741809807", "url:https://example.org/paper", "pmid:12345678", "   ", ""]
    )

    assert answered == {}
    assert seen == []


async def test_only_the_works_whose_venue_is_silent_are_asked_about() -> None:
    """One ask, and only for what the venue rung declined — mixed prefixes and general
    repositories, which is where the whole gap lives."""
    study, _pacer, seen = resolver(crossref_declares("posted-content"))

    await study.resolve(
        [
            "doi:10.2139/ssrn.1234567",  # venue: decided
            "doi:10.5281/zenodo.23451666",  # venue: silent
            "doi:10.5194/acp-2019-10",  # venue: silent
        ]
    )

    assert hosts(seen) == ["crossref"]
    assert "10.5281/zenodo.23451666" in seen[0].url.params["filter"]
    assert "10.5194/acp-2019-10" in seen[0].url.params["filter"]
    assert "ssrn" not in seen[0].url.params["filter"]


# ------------------------------------------------------------------ which registrant answers


async def test_crossref_is_asked_first_and_datacite_only_for_what_it_did_not_hold() -> None:
    """Two indexes of different registrars, not two opinions to reconcile: a work Crossref
    returned has an answer whatever that answer was, and the second registrant is not
    consulted about it.
    """
    study, _pacer, seen = resolver(
        crossref_only({"10.5194/acp-2019-10": "posted-content"}),
    )

    answered = await study.resolve(
        ["doi:10.5194/acp-2019-10", "doi:10.5281/zenodo.23451666"], timeout=2.0
    )

    assert answered == {
        "doi:10.5194/acp-2019-10": True,
    }
    assert hosts(seen) == ["crossref", "datacite"]
    # DataCite is asked only the one Crossref did not hold.
    assert "10.5194/acp-2019-10" not in seen[1].url.params["query"]
    assert "10.5281/zenodo.23451666" in seen[1].url.params["query"]


async def test_a_registrant_journal_article_is_not_a_preprint_and_is_answered_as_such() -> None:
    """Crossref is entitled to say "this is something else" — a Zenodo dataset, a Copernicus
    paper, a CSH journal article under the shared `10.1101/` prefix. That is an *answer*,
    and it is `False`, which is not the same as silence.
    """
    study, _pacer, _seen = resolver(
        crossref_only({"10.1101/gad.13.22.3027": "journal-article"}),
    )

    answered = await study.resolve(["doi:10.1101/gad.13.22.3027"])

    assert answered == {"doi:10.1101/gad.13.22.3027": False}


async def test_silence_is_absent_rather_than_false() -> None:
    """A work neither registrant spoke about is absent from the result — never `False`.

    `materialise`'s `is True` test is what keeps those apart: a key that is absent and a key
    that is `False` both leave the venue rung's answer alone, but only one of them claims the
    registrant was consulted and said no.
    """
    study, _pacer, _seen = resolver(crossref_only({}))

    answered = await study.resolve(["doi:10.5281/zenodo.23451666"])

    assert "doi:10.5281/zenodo.23451666" not in answered


async def test_datacites_preprint_is_an_answer_and_its_dataset_is_refused() -> None:
    """The whole of the gap this rung closes: a Zenodo preprint named by DataCite alone, and
    the dataset beside it correctly left unlabelled rather than called reviewed literature.
    """
    study, _pacer, _seen = resolver(
        datacite_only(
            {
                "10.5281/zenodo.1": ("Preprint", None),
                "10.5281/zenodo.2": ("Dataset", "Dataset"),
            }
        )
    )

    answered = await study.resolve(["doi:10.5281/zenodo.1", "doi:10.5281/zenodo.2"])

    assert answered == {
        "doi:10.5281/zenodo.1": True,
        "doi:10.5281/zenodo.2": False,
    }


async def test_two_identifiers_for_one_work_share_one_answer() -> None:
    """A candidate's `work` and an import entry's `doi:{doi}` can name the same work,
    and both callers look up their own spelling. One DOI is asked about once and every
    identity that asked for it receives the answer.
    """
    study, _pacer, seen = resolver(
        datacite_only({"10.5281/zenodo.1": ("Preprint", None)}),
    )

    answered = await study.resolve(["doi:10.5281/zenodo.1", "DOI:10.5281/Zenodo.1"])

    assert answered == {
        "doi:10.5281/zenodo.1": True,
        "DOI:10.5281/Zenodo.1": True,
    }
    assert len(seen) == 2  # Crossref, then DataCite — one request each, not one per identity


# --------------------------------------------------------------------- how much is asked


async def test_a_large_ask_is_sent_in_batches_rather_than_as_one_expression() -> None:
    study, _pacer, seen = resolver(crossref_declares("posted-content"))
    ids = [f"doi:10.5281/zenodo.{number}" for number in range(RESOLVE_BATCH + 1)]

    await study.resolve(ids, timeout=5.0)

    assert len(seen) == 2
    assert "filter" in seen[0].url.params and "filter" in seen[1].url.params


async def test_an_absurdly_large_ask_is_bounded_rather_than_walking_forever() -> None:
    """The caller's own limit is the real bound (`retrieval_candidate_limit`,
    `reference_manager_import_max_entries`); this is the backstop for one that is not."""
    study, _pacer, seen = resolver(crossref_declares("posted-content"))
    ids = [f"doi:10.5281/zenodo.{number}" for number in range(MAXIMUM_BATCHES * RESOLVE_BATCH + 25)]

    await study.resolve(ids, timeout=30.0)

    assert len(seen) == MAXIMUM_BATCHES


# ---------------------------------------------------------------- what happens when it fails


async def test_a_pacing_refusal_skips_the_request_and_leaves_every_work_unlabelled() -> None:
    """A refusal is a skip rather than a wait (§32.73): a write cannot be held open by a
    vendor that is cooling down, and the works keep a label that is still true of them.

    Both registrants are consulted and both refuse, and neither is asked to make a request —
    so the vendor's cooldown costs the label and nothing else.
    """
    study, pacer, seen = resolver(crossref_only({}), allowed=False)

    answered = await study.resolve(["doi:10.5281/zenodo.1"])

    assert answered == {}
    assert seen == []
    assert pacer.asked == [CROSSREF, DATACITE]


async def test_a_provider_that_fails_degrades_to_no_answer_rather_than_into_the_turn() -> None:
    """The providers package's standing rule, and the product rule with it: an unanswered
    work keeps the generic label, where a raised error would lose the whole candidate or
    fail the whole import."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise OSError("connection refused")

    study, _pacer, seen = resolver(handler)

    answered = await study.resolve(["doi:10.5281/zenodo.1", "doi:10.5194/acp-2019-10"])

    assert answered == {}
    assert hosts(seen) == ["crossref", "datacite"]


async def test_a_crossref_failure_still_lets_datacite_be_asked() -> None:
    """The two registrants fail independently. Crossref being down must not cost Eulen the
    Zenodo labels DataCite could still have given — that is half of the gap, thrown away for
    an unrelated outage."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if "crossref" in request.url.host:
            raise OSError("connection refused")
        return httpx2.Response(
            200,
            json={
                "data": [
                    {
                        "attributes": {
                            "doi": "10.5281/zenodo.1",
                            "types": {"resourceTypeGeneral": "Preprint"},
                        }
                    }
                ]
            },
        )

    study, _pacer, _seen = resolver(handler)

    answered = await study.resolve(["doi:10.5281/zenodo.1"])

    assert answered == {"doi:10.5281/zenodo.1": True}


async def test_a_caller_that_stops_waiting_keeps_what_was_answered_and_blames_nobody() -> None:
    """A turn's ranking ends when it ends. DataCite is cut off mid-request, as a cancellation,
    which the gate counts neither way; three failures in a row would take it from the next turns
    (§32.73). Crossref had answered by then, and its answer stands."""

    class Watching(StubPacer):
        ended: ClassVar[list[str]] = []

        @asynccontextmanager
        async def reserve(self, vendor: str, **options: Any) -> AsyncIterator[PacingDecision]:
            try:
                async with super().reserve(vendor, **options) as decision:
                    yield decision
            except BaseException as error:
                self.ended.append(f"{vendor}: {type(error).__name__}")
                raise

    class Silent:
        async def content_types(self, dois: Sequence[str], *, timeout: float) -> dict[str, str]:
            await asyncio.Event().wait()
            return {}

    study, _pacer, _seen = resolver(crossref_only({"10.5194/acp-2019-10": "posted-content"}))
    study = replace(
        study, datacite=cast(DataCiteProvider, Silent()), pacer=cast(ProviderPacer, Watching())
    )

    answered = await study.resolve(
        ["doi:10.5194/acp-2019-10", "doi:10.5281/zenodo.1"], until=time.monotonic() + 0.3
    )

    assert answered == {"doi:10.5194/acp-2019-10": True}
    assert Watching.ended == [f"{DATACITE}: CancelledError"]


async def test_nothing_to_ask_costs_nothing() -> None:
    """An ask that is entirely venue-decided, or entirely non-DOI, is the import path's
    ordinary case. It must not reserve a pacing slot it is not going to spend."""
    study, pacer, seen = resolver(crossref_only({}))

    answered = await study.resolve([])

    assert answered == {}
    assert seen == []
    assert pacer.asked == []


def test_the_constants_name_the_bounds_callers_are_measured_against() -> None:
    """Pinned so a change to any of them is a deliberate one.

    `RESOLVE_BATCH` is the bound both adapters already work to
    (`external.jobs.VERIFY_BATCH`, `providers.datacite.MAX_QUERY_DOIS`), and asserting the
    equality is how a batch that grew past it in one place is caught here.
    """
    from eulen.knowledge.external.jobs import VERIFY_BATCH
    from eulen.knowledge.external.providers.datacite import MAX_QUERY_DOIS

    assert RESOLVE_BATCH == MAX_QUERY_DOIS == VERIFY_BATCH
    assert MAXIMUM_BATCHES > 1
