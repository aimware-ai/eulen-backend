"""§10.5's cross-encoder stage, and the honest absence of one (§18.9 Group C, §32.44).

**The stage is a "better results at fewer tokens" move, not a capability.** It reaches no
provider, spends no credits and is platform-borne CPU — so every failure path here returns
the input order rather than raising. §10.5 places it last precisely because everything
before it has already ranked, and a reranker that raised would turn a quality improvement
into an outage on the busiest path in the product.

The library is exercised through a stand-in registered in `sys.modules`. That is not a
stub of Eulen's own code: `CrossEncoderReranker` is the adapter, and what these tests check
is the adapter — that it maps results back by index, that it survives a model it cannot
load, and that it refuses to let a library shrink the candidate set. Running a real
cross-encoder would download half a gigabyte of weights to assert the same three things.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from eulen.knowledge import rerank
from eulen.knowledge.passages import Passage
from eulen.knowledge.rerank import CrossEncoderReranker, NoReranker


def passage(label: str, score: float = 0.5) -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title=label,
        text=f"{label} body",
        disclosure="course material",
        score=score,
    )


@dataclass
class _Result:
    doc_id: int
    score: float


@dataclass
class _Results:
    results: list[_Result]


class _Ranker:
    """A `rerankers` model that reverses its input, or misbehaves on demand."""

    def __init__(self, *, drops: bool = False, raises: bool = False) -> None:
        self.drops = drops
        self.raises = raises

    def rank(self, *, query: str, docs: list[str], doc_ids: list[int]) -> _Results:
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


# ------------------------------------------------------------------ no model at all ---


def test_an_unconfigured_deployment_gets_a_real_stage() -> None:
    """`build` returns an implementation either way rather than `None`: a `None` would make
    one of §10.5's five stages an `if` at the call site, which is how a stage gets skipped
    somewhere and not somewhere else."""
    stage = rerank.build(None)

    assert isinstance(stage, NoReranker)
    assert not stage.is_configured


async def test_the_absent_stage_returns_the_candidates_untouched() -> None:
    """The four stages in front of it have already produced a real ordering, and a stage
    that refused would discard their work over a model that is not installed."""
    candidates = [passage("a"), passage("b")]

    assert await NoReranker().rerank("query", candidates) == tuple(candidates)


def test_a_configured_model_gets_the_cross_encoder() -> None:
    stage = rerank.build("some/cross-encoder")

    assert isinstance(stage, CrossEncoderReranker)
    assert stage.is_configured


# ----------------------------------------------------------------- with a model ---


async def test_the_stage_reorders_by_the_librarys_result_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Results are mapped back by **index**, not by text: matching on text would collide
    whenever two chunks of one page share a sentence."""
    _install(monkeypatch, lambda model, **_: _Ranker())
    first, second = passage("first"), passage("second")

    ordered = await CrossEncoderReranker("m").rerank("query", [first, second])

    assert [entry.document_title for entry in ordered] == ["second", "first"]


async def test_the_stage_carries_the_librarys_scores_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So §8.4's priority-4 truncation drops the lowest-*reranked* passage rather than the
    lowest-scoring one from a stage that has been superseded."""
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


async def test_an_empty_candidate_set_never_loads_a_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rung that found nothing must not pay for a model load to reorder nothing."""

    def factory(model: str, **_: Any) -> _Ranker:  # pragma: no cover — must not be called
        raise AssertionError("the model was loaded for an empty candidate set")

    _install(monkeypatch, factory)

    assert await CrossEncoderReranker("m").rerank("q", []) == ()
