"""§10.5's rerank stage: the hosted GPU route, the local cross-encoder, and the honest
absence of one (§18.9, §32.44).

**The stage is a "better results at fewer tokens" move, not a capability**, so every failure
path here returns the input order rather than raising. Its billed receipts are charged once,
to the action that asked through the caller's `charge`, or to Eulen's own record when no
action did. §10.5 places it last precisely because
everything before it has already ranked, and a reranker that raised would turn a quality
improvement into an outage on the busiest path in the product.

The hosted route is exercised through `httpx2.MockTransport` — the same seam every other
provider test uses (§29.3) — and the `rerankers` library through a stand-in registered in
`sys.modules`. Neither is a stub of Eulen's own code: the classes under test are the
adapters, and what these tests check is that they map results back by index, bound their own
call, and refuse to let a route or a library change the candidate count. Running a real
cross-encoder would download half a gigabyte of weights to assert the same things.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx2
import pytest

from eulen.accounts.credits import CallClearance
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.inference.client import CredentialReference
from eulen.knowledge import rerank
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import CrossEncoderReranker, HostedReranker, NoReranker


def _answer(scores: list[float], tokens: object = None) -> dict[str, object]:
    """The gateway's rerank answer: each score at its candidate's index, and the billed tokens
    where the receipt states them."""
    answer: dict[str, object] = {
        "results": [
            {"index": index, "relevance_score": score} for index, score in enumerate(scores)
        ]
    }
    if tokens is not None:
        answer["usage"] = {"total_tokens": tokens}
    return answer


def passage(label: str, score: float = 0.5) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title=label,
        text=f"{label} body",
        disclosure="course material",
        score=score,
    )


def credential() -> CredentialReference:
    return CredentialReference(entry_point="RETRIEVAL_RERANKER_API_KEY", read=lambda: "k" * 24)


@pytest.mark.parametrize("status,scores", [(200, [0.1, 0.9]), (200, []), (503, [])])
async def test_a_billed_receipt_is_recorded_even_when_scoring_degrades(
    status: int, scores: list[float]
) -> None:
    stage = hosted(lambda _: httpx2.Response(status, json=_answer(scores, 217)))
    recorded: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        recorded.append(call)

    stage.record = record
    await stage.rerank("query", [passage("a"), passage("b")])
    assert len(recorded) == 1
    assert recorded[0].purpose is ComputePurpose.RERANKING
    assert recorded[0].input_tokens == 217
    assert not recorded[0].estimated


async def test_a_requesting_actions_charge_takes_the_receipt_instead_of_the_platform() -> None:
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.9], 217)))
    platform: list[ModelCall] = []
    charged: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        platform.append(call)

    async def charge(call: ModelCall) -> None:
        charged.append(call)

    stage.record = record
    await stage.rerank("query", [passage("a"), passage("b")], charge=charge)
    assert platform == []
    assert [(call.purpose, call.input_tokens) for call in charged] == [
        (ComputePurpose.RERANKING, 217)
    ]


async def test_an_unbilled_route_charges_nobody_even_when_an_action_asks() -> None:
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.4, 0.3], 217)))
    charged: list[ModelCall] = []

    async def charge(call: ModelCall) -> None:
        charged.append(call)

    assert stage.record is None
    await stage.rerank("query", [passage("a"), passage("b")], charge=charge)
    assert charged == []


async def test_each_billed_attempt_of_a_retried_call_is_charged_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant)
    answers = [
        httpx2.Response(503, json={"usage": {"total_tokens": 100}}),
        httpx2.Response(200, json=_answer([0.2, 0.8], 120)),
    ]
    stage = hosted(lambda _: answers.pop(0), retries=1)
    platform: list[ModelCall] = []
    charged: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        platform.append(call)

    async def charge(call: ModelCall) -> None:
        charged.append(call)

    stage.record = record
    await stage.rerank("query", [passage("a"), passage("b")], charge=charge)
    assert platform == []
    assert [call.input_tokens for call in charged] == [100, 120]


@pytest.mark.parametrize("tokens", [None, True, -1, "217"])
async def test_an_unverified_receipt_is_not_recorded_as_measured_or_free(
    tokens: object, caplog: pytest.LogCaptureFixture
) -> None:
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.2], tokens)))
    recorded: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        recorded.append(call)

    stage.record = record
    await stage.rerank("query", [passage("a"), passage("b")])
    assert not recorded
    assert "cost unverified" in caplog.text


async def test_a_closed_account_never_reaches_the_hosted_provider(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def unexpected(_: httpx2.Request) -> httpx2.Response:
        raise AssertionError("A closed account cannot spend.")

    stage = hosted(unexpected)

    async def closed() -> str | None:
        return "account_unavailable"

    stage.allowed = closed
    # Two candidates: one has one order, so the stage answers before it consults `allowed`
    # and the test would prove nothing about the refusal.
    candidates = [passage("a"), passage("b")]
    with caplog.at_level(logging.INFO):
        assert await stage.rerank("query", candidates) == tuple(candidates)

    assert [getattr(record, "reranker_outcome", None) for record in caplog.records] == [
        "degraded:account_unavailable"
    ]


async def test_an_unpriced_route_is_recorded_apart_from_a_closed_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both keep the produced order, and the recorded outcome says which: a pricing gap must
    not read as an account problem."""
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.2], 1)))

    async def unpriced() -> str | None:
        return "unpriced"

    stage.allowed = unpriced
    candidates = [passage("a"), passage("b")]
    with caplog.at_level(logging.INFO):
        assert await stage.rerank("query", candidates) == tuple(candidates)

    assert [getattr(record, "reranker_outcome", None) for record in caplog.records] == [
        "degraded:unpriced"
    ]


async def test_cancellation_records_the_received_usage_before_leaving() -> None:
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.2], 217)))
    entered = asyncio.Event()
    finish = asyncio.Event()
    recorded: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        entered.set()
        await finish.wait()
        recorded.append(call)

    stage.record = record
    pending = asyncio.create_task(stage.rerank("query", [passage("a"), passage("b")]))
    await entered.wait()
    pending.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert len(recorded) == 1


def hosted(
    handler: Any, *, timeout: float = 1.0, retries: int = 0, hedge: float | None = None
) -> HostedReranker:
    return HostedReranker(
        base_url="https://gateway.example/api/v1",
        model="a/reranker",
        credential=credential(),
        timeout_seconds=timeout,
        max_retries=retries,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        hedge_seconds=hedge,
    )


@pytest.mark.parametrize("indices", [[0, 0], [True, 0], [0, 2], [-1, 0]])
async def test_indexed_scores_cannot_duplicate_or_replace_candidates(indices: list[object]) -> None:
    candidates = [passage("a"), passage("b")]
    stage = hosted(
        lambda _: httpx2.Response(
            200,
            json={"results": [{"index": index, "relevance_score": 0.9} for index in indices]},
        )
    )
    assert await stage.rerank("query", candidates) == tuple(candidates)


# ------------------------------------------------------------------ no model at all ---


def test_an_unconfigured_deployment_gets_a_real_stage() -> None:
    """`build` returns an implementation either way rather than `None`: a `None` would make
    one of §10.5's five stages an `if` at the call site, which is how a stage gets skipped
    somewhere and not somewhere else."""
    stage = rerank.build(model=None)

    assert isinstance(stage, NoReranker)


async def test_the_absent_stage_returns_the_candidates_untouched() -> None:
    """The four stages in front of it have already produced a real ordering, and a stage
    that refused would discard their work over a model that is not installed."""
    candidates = [passage("a"), passage("b")]

    assert await NoReranker().rerank("query", candidates) == tuple(candidates)


def test_a_configured_model_gets_the_local_cross_encoder() -> None:
    """A model with no route is the self-hosted path, not a mistake."""
    stage = rerank.build(model="some/cross-encoder")

    assert isinstance(stage, CrossEncoderReranker)


def test_a_configured_route_gets_the_hosted_reranker() -> None:
    """A model with a route is the production path — GPU inference where CPU inference could
    not finish inside the budget (§10.5)."""
    stage = rerank.build(
        model="a/reranker",
        base_url="https://gateway.example/api/v1",
        credential=credential(),
    )

    assert isinstance(stage, HostedReranker)


def test_a_route_without_a_model_is_the_absent_state() -> None:
    """A route with no model is the same honest absence as no route at all — there is nothing
    to name in the URL (§32.44)."""
    stage = rerank.build(model=None, base_url="https://gateway.example/api/v1")

    assert isinstance(stage, NoReranker)


def test_a_route_without_a_credential_reference_is_refused() -> None:
    """A hosted reranker is built from a credential *reference* over settings, never a key
    literal (§9.3, §21.1), so omitting one is a programming error rather than a silent
    credential-less route."""
    with pytest.raises(ValueError):
        rerank.build(model="a/reranker", base_url="https://gateway.example/api/v1")


# --------------------------------------------------------------- the hosted route ---


async def test_the_hosted_stage_reorders_by_the_returned_scores() -> None:
    """Results are mapped back **by index**, not by text: matching on text would collide
    whenever two chunks of one page share a sentence."""
    sent: dict[str, Any] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent["url"] = str(request.url)
        return httpx2.Response(200, json=_answer([0.1, 0.9]))

    first, second = passage("first"), passage("second")
    ordered = await hosted(respond).rerank("query", [first, second])

    assert [entry.document_title for entry in ordered] == ["second", "first"]
    assert sent["url"] == "https://gateway.example/api/v1/rerank"


async def test_the_hosted_stage_sends_one_query_and_the_candidates_in_order() -> None:
    import json

    seen: dict[str, Any] = {}

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.update(json.loads(request.content))
        return httpx2.Response(200, json=_answer([0.5, 0.5]))

    await hosted(respond).rerank("the question", [passage("a"), passage("b")])

    assert seen == {
        "model": "a/reranker",
        "query": "the question",
        "documents": ["a body", "b body"],
        "top_n": 2,
        "provider": {"data_collection": "deny"},
    }


async def test_the_hosted_stage_understands_an_indexed_result_shape() -> None:
    """The gateway answers an indexed results list, mapped back by index rather than by
    position or by text (two chunks of one page can share a sentence)."""
    payload = {
        "results": [{"index": 0, "relevance_score": 0.2}, {"index": 1, "relevance_score": 0.8}]
    }

    ordered = await hosted(lambda _request: httpx2.Response(200, json=payload)).rerank(
        "query", [passage("a"), passage("b")]
    )

    assert [entry.document_title for entry in ordered] == ["b", "a"]


async def test_the_hosted_stage_carries_the_returned_scores_back() -> None:
    """So §8.4's priority-4 truncation drops the lowest-*reranked* passage rather than the
    lowest-scoring one from a stage that has been superseded."""
    ordered = await hosted(
        lambda _request: httpx2.Response(200, json=_answer([0.25, 0.75]))
    ).rerank("query", [passage("a"), passage("b")])

    assert ordered[0].score == 0.75
    assert ordered[1].score == 0.25


async def test_a_hosted_route_that_refuses_keeps_the_produced_order() -> None:
    """A 5xx is a provider failure, not the turn's: the ordering degrades to what the four
    stages in front of it produced."""
    attempts = 0

    def failing(_request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(503, text="unavailable")

    candidates = [passage("a"), passage("b")]

    assert await hosted(failing).rerank("q", candidates) == tuple(candidates)
    assert attempts == 1


async def test_a_hosted_route_is_retried_on_a_transient_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient status is worth one retry; the backoff is neutralised so the test measures
    the retry policy rather than the clock."""
    monkeypatch.setattr(rerank, "BACKOFF_BASE_SECONDS", 0.0)
    statuses = iter([503, 200])

    def flaky(_request: httpx2.Request) -> httpx2.Response:
        status = next(statuses)
        if status == 200:
            return httpx2.Response(200, json=_answer([0.9, 0.1]))
        return httpx2.Response(status, text="try again")

    ordered = await hosted(flaky, retries=1).rerank("q", [passage("a"), passage("b")])

    assert [entry.document_title for entry in ordered] == ["a", "b"]


async def test_a_hosted_route_with_a_mismatched_score_count_keeps_the_produced_order() -> None:
    """A route that returned fewer scores than candidates must not shrink the selection:
    §10.5 asks the stage to *reorder*, and the caller's own `top_k` is what filters."""
    candidates = [passage("a"), passage("b"), passage("c")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json=_answer([0.9]))).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_a_hosted_route_that_is_unreachable_keeps_the_produced_order() -> None:
    """A transport failure is the same fact as a 5xx from the student's side: the ordering
    degrades rather than the retrieval failing."""

    def unreachable(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route to host")

    candidates = [passage("a"), passage("b")]

    assert await hosted(unreachable).rerank("q", candidates) == tuple(candidates)


async def test_a_hosted_call_that_times_out_keeps_the_produced_order() -> None:
    """The stage bounds its own call, so a slow route costs the ordering rather than the
    rung's whole deadline — which would report retrieval as an `error`."""

    def slow(_request: httpx2.Request) -> httpx2.Response:
        raise httpx2.TimeoutException("too slow")

    candidates = [passage("a"), passage("b")]

    assert await hosted(slow).rerank("q", candidates) == tuple(candidates)


def test_a_rerank_is_bounded_by_its_ceiling_or_what_the_caller_has_left() -> None:
    """The rung's own deadline is the binding one: a rerank that outlives it turns the rung
    into an `error`, every passage lost rather than only their order."""
    now = time.monotonic()

    assert rerank.bounded(5.0, None) == 5.0
    assert rerank.bounded(5.0, now + 60.0) == 5.0
    assert rerank.bounded(5.0, now + 2.0) == pytest.approx(
        2.0 - rerank.DEADLINE_MARGIN_SECONDS, abs=0.05
    )


async def test_a_caller_with_no_time_left_keeps_its_order_without_calling_the_route() -> None:
    """A call given less than `MINIMUM_RERANK_SECONDS` would time out having been paid for."""

    def unexpected(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("the route was called with no time left to answer")

    candidates = [passage("a"), passage("b")]

    ordered = await hosted(unexpected, timeout=5.0).rerank(
        "q", candidates, deadline=time.monotonic()
    )

    assert ordered == tuple(candidates)


async def test_a_slow_route_is_cut_at_the_callers_deadline_not_at_the_ceiling() -> None:
    """The ceiling covers the slowest call measured (`eval/launch/rerank_latency.json`); the
    caller's deadline is what keeps a slow one from costing the rung."""

    async def slow(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(10.0)
        return httpx2.Response(200, json=_answer([0.1, 0.9]))  # pragma: no cover

    candidates = [passage("a"), passage("b")]
    started = time.monotonic()

    ordered = await hosted(slow, timeout=30.0).rerank("q", candidates, deadline=started + 0.8)

    assert ordered == tuple(candidates)
    assert time.monotonic() - started < 1.0


async def test_a_hosted_route_that_answers_a_non_finite_score_is_still_ordered() -> None:
    """A `nan` reads as zero, so the order cannot depend on an unfalsifiable comparison.
    Sent as raw text because `JSON` proper cannot carry it, which is exactly the kind of
    body a route may still emit."""
    body = (
        '{"results": [{"index": 0, "relevance_score": NaN}, {"index": 1, "relevance_score": 0.4}]}'
    )

    ordered = await hosted(lambda _request: httpx2.Response(200, text=body)).rerank(
        "q", [passage("a"), passage("b")]
    )

    assert [entry.document_title for entry in ordered] == ["b", "a"]


async def test_a_hosted_route_that_is_not_a_json_object_keeps_the_produced_order() -> None:
    """A body that is not the documented object is a contract failure, not a reason to rank
    on a guess."""
    candidates = [passage("a"), passage("b")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json=[1, 2])).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_a_hosted_route_with_an_out_of_range_index_keeps_the_produced_order() -> None:
    """An indexed result that names a candidate that does not exist cannot be mapped back, so
    the produced order stands."""
    payload = {
        "results": [
            {"index": 5, "relevance_score": 0.9},
            {"index": 1, "relevance_score": 0.2},
        ]
    }
    candidates = [passage("a"), passage("b")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json=payload)).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_a_hosted_route_with_a_mismatched_result_count_keeps_the_produced_order() -> None:
    payload = {"results": [{"index": 0, "relevance_score": 0.9}]}
    candidates = [passage("a"), passage("b")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json=payload)).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_a_hosted_route_with_neither_documented_shape_keeps_the_produced_order() -> None:
    candidates = [passage("a"), passage("b")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json={"unexpected": True})).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_closing_a_hosted_reranker_leaves_a_shared_client_usable() -> None:
    """A pool the caller owns is never closed by the stage that borrowed it."""
    stage = hosted(lambda _request: httpx2.Response(200, json=_answer([0.1, 0.9])))

    await stage.aclose()
    ordered = await stage.rerank("q", [passage("a"), passage("b")])

    assert [entry.document_title for entry in ordered] == ["b", "a"]


async def test_a_hosted_route_with_a_malformed_result_entry_keeps_the_produced_order() -> None:
    """An indexed result whose entry is not an object cannot be read, so the order stands."""
    candidates = [passage("a"), passage("b")]

    ordered = await hosted(lambda _request: httpx2.Response(200, json={"results": [1, 2]})).rerank(
        "q", candidates
    )

    assert ordered == tuple(candidates)


async def test_a_hosted_route_with_a_non_numeric_score_is_still_ordered() -> None:
    """A non-numeric score reads as zero, so the ordering still uses the numeric ones."""
    body = (
        '{"results": [{"index": 0, "relevance_score": "not-a-number"}, '
        '{"index": 1, "relevance_score": 0.4}]}'
    )

    ordered = await hosted(lambda _request: httpx2.Response(200, text=body)).rerank(
        "q", [passage("a"), passage("b")]
    )

    assert [entry.document_title for entry in ordered] == ["b", "a"]


async def test_a_hosted_route_with_no_credential_keeps_the_produced_order() -> None:
    """An unset credential (§32.44) degrades the ordering rather than raising, exactly like
    every other failure — a missing key must not fail the turn."""
    stage = HostedReranker(
        base_url="https://gateway.example/api/v1",
        model="a/reranker",
        credential=CredentialReference(entry_point="RETRIEVAL_RERANKER_API_KEY", read=lambda: None),
        timeout_seconds=1.0,
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda _request: httpx2.Response(200, json=_answer([0.9, 0.1]))
            )
        ),
    )
    candidates = [passage("a"), passage("b")]

    assert await stage.rerank("q", candidates) == tuple(candidates)


async def test_building_a_hosted_reranker_without_a_client_owns_one() -> None:
    """A deployment without an injected transport builds and owns its own pool — the seam
    `build` exposes is for §29.3's fixtures, not a requirement."""
    stage = rerank.build(
        model="a/reranker",
        base_url="https://gateway.example/api/v1",
        credential=credential(),
    )

    assert isinstance(stage, HostedReranker)
    assert stage._owns_client is True
    await stage.aclose()


async def test_an_empty_candidate_set_never_calls_the_route() -> None:
    """A rung that found nothing must not spend a provider call to reorder nothing."""
    called = False

    def respond(_request: httpx2.Request) -> httpx2.Response:  # pragma: no cover
        nonlocal called
        called = True
        return httpx2.Response(200, json=_answer([]))

    assert await hosted(respond).rerank("q", []) == ()
    assert not called


# ----------------------------------------------------------------- with a model ---


@dataclass
class _Result:
    doc_id: int
    score: float


@dataclass
class _Results:
    results: list[_Result]


class _Ranker:
    """A `rerankers` model that reverses its input, or misbehaves on demand."""

    def __init__(self, *, drops: bool = False, raises: bool = False, delay: float = 0.0) -> None:
        self.drops = drops
        self.raises = raises
        self.delay = delay

    def rank(self, *, query: str, docs: list[str], doc_ids: list[int]) -> _Results:
        if self.delay:
            time.sleep(self.delay)
        if self.raises:
            raise RuntimeError("the cross-encoder failed")
        ordered = list(reversed(doc_ids))
        if self.drops:
            ordered = ordered[:-1]
        return _Results(
            results=[
                _Result(doc_id=identifier, score=1.0 - index / 10)
                for index, identifier in enumerate(ordered)
            ]
        )


def _install(monkeypatch: pytest.MonkeyPatch, factory: Any) -> None:
    """Register a `rerankers` module the adapter will import."""
    module = type(sys)("rerankers")
    module.Reranker = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rerankers", module)


async def test_the_stage_reorders_by_the_librarys_result_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, lambda model, **_: _Ranker())
    first, second = passage("first"), passage("second")

    ordered = await CrossEncoderReranker("m").rerank("query", [first, second])

    assert [entry.document_title for entry in ordered] == ["second", "first"]


async def test_the_stage_carries_the_librarys_scores_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, lambda model, **_: _Ranker())

    ordered = await CrossEncoderReranker("m").rerank("query", [passage("a"), passage("b")])

    assert ordered[0].score > ordered[1].score


async def test_a_model_type_is_passed_through_when_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The library cannot always infer a backend from the identifier alone, and the type is
    configuration so the model choice stays a variable (§30.3)."""
    seen: dict[str, Any] = {}

    def factory(model: str, **kwargs: Any) -> _Ranker:
        seen.update({"model": model, **kwargs})
        return _Ranker()

    _install(monkeypatch, factory)

    await CrossEncoderReranker("m", model_type="cross-encoder").rerank("q", [passage("a")])

    assert seen == {"model": "m", "model_type": "cross-encoder"}


# --------------------------------------------------------------- when it misbehaves ---


async def test_a_model_that_will_not_load_disables_the_stage_permanently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing backend or an unreachable weights host does not become reachable between
    two turns of one process, and retrying would put a failed download in front of every
    grounded question for the life of the deployment."""
    attempts = 0

    def factory(model: str, **_: Any) -> _Ranker:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("no such model")

    _install(monkeypatch, factory)
    stage = CrossEncoderReranker("m")
    candidates = [passage("a"), passage("b")]

    assert await stage.rerank("q", candidates) == tuple(candidates)
    assert await stage.rerank("q", candidates) == tuple(candidates)
    assert attempts == 1


async def test_a_rerank_that_raises_keeps_the_hybrid_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, lambda model, **_: _Ranker(raises=True))
    candidates = [passage("a"), passage("b")]

    assert await CrossEncoderReranker("m").rerank("q", candidates) == tuple(candidates)


async def test_a_library_that_drops_candidates_is_not_allowed_to_shrink_the_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§10.5 asks the stage to *reorder* top ~50 into top k; the caller's own `top_k` is
    what filters, and a reranker that quietly returned fewer would shrink the selection
    without anything saying so."""
    _install(monkeypatch, lambda model, **_: _Ranker(drops=True))
    candidates = [passage("a"), passage("b"), passage("c")]

    assert await CrossEncoderReranker("m").rerank("q", candidates) == tuple(candidates)


async def test_a_cross_encoder_that_exceeds_its_budget_keeps_the_hybrid_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CPU pass that cannot finish inside the stage's own bound degrades the ordering
    rather than letting the rung's deadline turn the retrieval into an `error`."""
    _install(monkeypatch, lambda model, **_: _Ranker(delay=1.0))
    candidates = [passage("a"), passage("b")]

    ordered = await CrossEncoderReranker("m", timeout_seconds=0.05).rerank("q", candidates)

    assert ordered == tuple(candidates)


async def test_a_cross_encoder_is_cut_at_the_callers_deadline_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, lambda model, **_: _Ranker(delay=1.0))
    candidates = [passage("a"), passage("b")]
    started = time.monotonic()

    ordered = await CrossEncoderReranker("m", timeout_seconds=30.0).rerank(
        "q", candidates, deadline=started + 0.6
    )

    assert ordered == tuple(candidates)
    assert time.monotonic() - started < 0.9


async def test_an_empty_candidate_set_never_loads_a_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung that found nothing must not pay for a model load to reorder nothing."""

    def factory(model: str, **_: Any) -> _Ranker:  # pragma: no cover — must not be called
        raise AssertionError("the model was loaded for an empty candidate set")

    _install(monkeypatch, factory)

    assert await CrossEncoderReranker("m").rerank("q", []) == ()


async def test_an_account_closed_between_attempts_is_not_retried_and_keeps_its_charge(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The first, billed attempt is charged; the account closes before the retry, so the
    retry is never sent, the candidates keep their order, and the outcome says why."""
    monkeypatch.setattr(rerank, "BACKOFF_BASE_SECONDS", 0.0)
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(503, json={"usage": {"total_tokens": 90}})

    stage = hosted(answer, retries=2)
    checks: list[str | None] = [None, "account_unavailable"]

    async def allowed() -> str | None:
        return checks.pop(0)

    charged: list[ModelCall] = []

    async def charge(call: ModelCall) -> None:
        charged.append(call)

    async def platform(call: ModelCall) -> None:
        raise AssertionError("A charged action's receipt never reaches the platform.")

    stage.allowed = allowed
    stage.record = platform
    candidates = [passage("a"), passage("b")]

    with caplog.at_level(logging.INFO, logger="eulen.knowledge.rerank"):
        assert await stage.rerank("query", candidates, charge=charge) == tuple(candidates)
    assert len(sent) == 1
    assert [call.input_tokens for call in charged] == [90]
    assert [getattr(record, "reranker_outcome", None) for record in caplog.records] == [
        "degraded:account_unavailable"
    ]


async def test_a_failure_without_a_json_receipt_is_logged_as_unverified_not_charged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stage = hosted(lambda _: httpx2.Response(502, text="<html>bad gateway</html>"))
    recorded: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        recorded.append(call)

    stage.record = record
    candidates = [passage("a"), passage("b")]

    assert await stage.rerank("query", candidates) == tuple(candidates)
    assert recorded == []
    assert "cost unverified" in caplog.text


async def test_a_single_candidate_is_not_sent_to_the_route() -> None:
    """One candidate has one order; a call would only spend time the rung's deadline needs."""

    def unexpected(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("a single candidate was sent to the rerank route")

    only = [passage("a")]

    assert await hosted(unexpected, timeout=5.0).rerank("q", only) == tuple(only)


async def test_a_prompt_answer_sends_no_duplicate() -> None:
    calls: list[int] = []

    def fast(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(200, json=_answer([0.1, 0.9]))

    ordered = await hosted(fast, timeout=5.0, hedge=1.0).rerank("q", [passage("a"), passage("b")])

    assert [p.text for p in ordered] == ["b body", "a body"]
    assert len(calls) == 1


async def test_a_slow_request_is_hedged_and_only_the_answer_used_is_charged() -> None:
    """A spike in one request costs the duplicate's latency, not the ceiling (`_post`); the
    duplicate's receipt is charged, and the cancelled request, which returned none, is not."""
    calls: list[int] = []

    async def first_slow(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(10.0)
        return httpx2.Response(200, json=_answer([0.1, 0.9], 50))

    charged: list[ModelCall] = []

    async def charge(call: ModelCall) -> None:
        charged.append(call)

    stage = hosted(first_slow, timeout=5.0, hedge=0.05)

    async def record(call: ModelCall) -> None:  # pragma: no cover - the action is charged
        raise AssertionError("the platform was charged for an action's rerank")

    stage.record = record
    started = time.monotonic()
    ordered = await stage.rerank("q", [passage("a"), passage("b")], charge=charge)

    assert [p.text for p in ordered] == ["b body", "a body"]
    assert len(calls) == 2
    assert time.monotonic() - started < 1.0
    assert [call.input_tokens for call in charged] == [50]


async def test_a_failed_slow_request_is_covered_by_its_duplicate() -> None:
    calls: list[int] = []

    async def first_fails_late(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(0.2)
            raise httpx2.ConnectError("reset")
        await asyncio.sleep(0.4)
        return httpx2.Response(200, json=_answer([0.1, 0.9]))

    ordered = await hosted(first_fails_late, timeout=5.0, hedge=0.05).rerank(
        "q", [passage("a"), passage("b")]
    )

    assert [p.text for p in ordered] == ["b body", "a body"]


@pytest.mark.parametrize("refusal", [429, 503])
async def test_a_refused_duplicate_does_not_cancel_the_request_still_being_answered(
    refusal: int,
) -> None:
    calls: list[int] = []

    async def first_slow_second_refused(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 2:
            return httpx2.Response(refusal, json={"error": "no"})
        await asyncio.sleep(0.3)
        return httpx2.Response(200, json=_answer([0.1, 0.9], 50))

    clearing = Clearing()
    stage = hosted(first_slow_second_refused, timeout=5.0, hedge=0.05)
    stage.record = _platform

    ordered = await stage.rerank("q", [passage("a"), passage("b")], charge=clearing)

    assert [p.text for p in ordered] == ["b body", "a body"]
    assert len(calls) == 2
    assert [call.input_tokens for call in clearing.charged] == [50]
    # Only the server error may have been billed without saying so (§32.110).
    assert clearing.concluded == [refusal == 503]


async def test_when_both_requests_are_refused_the_call_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rerank, "BACKOFF_BASE_SECONDS", 0.0)
    calls: list[int] = []

    async def refused_twice(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) > 2:
            return httpx2.Response(200, json=_answer([0.1, 0.9]))
        await asyncio.sleep(0.1)
        return httpx2.Response(429, json={"error": "no"})

    ordered = await hosted(refused_twice, timeout=5.0, retries=1, hedge=0.05).rerank(
        "q", [passage("a"), passage("b")]
    )

    assert [p.text for p in ordered] == ["b body", "a body"]
    assert len(calls) == 3


async def test_when_both_requests_fail_the_stage_keeps_the_produced_order() -> None:
    async def always_fails(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(0.1)
        raise httpx2.ConnectError("unreachable")

    candidates = [passage("a"), passage("b")]

    assert await hosted(always_fails, timeout=5.0, hedge=0.05).rerank("q", candidates) == tuple(
        candidates
    )


# ------------------------------------------------------------- the student's ceiling ---


class Clearing:
    """A charge bound to a student's ceiling: says yes or no, and remembers what it was told."""

    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.cleared: list[int] = []
        self.concluded: list[bool] = []
        self.charged: list[ModelCall] = []

    async def __call__(self, call: ModelCall) -> None:
        self.charged.append(call)

    async def clear(
        self, *, model: str, estimated_input_tokens: int, at: datetime
    ) -> CallClearance:
        self.cleared.append(estimated_input_tokens)
        return CallClearance(allowed=self.allowed, exposure=uuid.uuid4() if self.allowed else None)

    async def conclude(self, clearance: CallClearance, *, billed: bool) -> None:
        self.concluded.append(billed)


async def _platform(_: ModelCall) -> None:
    return None


async def test_a_rerank_clears_the_ceiling_and_closes_with_its_receipt() -> None:
    clearing = Clearing()
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.9], 40)))
    stage.record = _platform

    await stage.rerank("query", [passage("a"), passage("b")], charge=clearing)

    assert len(clearing.cleared) == 1
    assert clearing.cleared[0] > 0
    assert [call.input_tokens for call in clearing.charged] == [40]
    assert clearing.concluded == [False]


async def test_a_rerank_the_ceiling_refuses_never_leaves_and_keeps_the_order() -> None:
    sent: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=_answer([0.1, 0.9], 40))

    stage = hosted(respond)
    stage.record = _platform
    candidates = [passage("a"), passage("b")]

    ordered = await stage.rerank("query", candidates, charge=Clearing(allowed=False))

    assert sent == []
    assert ordered == tuple(candidates)


async def test_an_answer_that_hid_its_bill_stays_on_the_record() -> None:
    clearing = Clearing()
    stage = hosted(lambda _: httpx2.Response(200, json=_answer([0.1, 0.9])))
    stage.record = _platform

    await stage.rerank("query", [passage("a"), passage("b")], charge=clearing)

    assert clearing.concluded == [True]


@pytest.mark.parametrize(("status", "billed"), [(503, True), (400, False), (429, False)])
async def test_a_server_error_stays_on_the_record_and_a_refusal_does_not(
    status: int, billed: bool
) -> None:
    """§32.110: the gateway may bill a failed request's prompt; a refusal ran nothing."""
    clearing = Clearing()
    stage = hosted(lambda _: httpx2.Response(status, json={"error": "no"}), retries=0)
    stage.record = _platform

    await stage.rerank("question", [passage("a"), passage("b")], charge=clearing)

    assert clearing.concluded == [billed]


async def test_a_rerank_that_never_answered_stays_on_the_record() -> None:
    clearing = Clearing()

    def unreachable(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route")

    stage = hosted(unreachable, retries=0)
    stage.record = _platform
    candidates = [passage("a"), passage("b")]

    assert await stage.rerank("q", candidates, charge=clearing) == tuple(candidates)
    assert clearing.concluded == [True]
