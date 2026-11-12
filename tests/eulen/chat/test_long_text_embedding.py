"""A text of any length is embedded whole, and reported at what it cost (§11.6, §32.108)."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any, cast

import pytest

from config import Environment, load_settings
from eulen.accounts.ledger import ModelCall
from eulen.accounts.pricing.bounds import (
    EMBEDDING_SEGMENT_CHARACTERS,
    EMBEDDING_SEGMENT_TOKENS,
    INPUT_TOLERANCE,
    input_bound,
)
from eulen.chat.runtime import build_embedder, embedding_segments, pooled_vector
from eulen.inference.client import InferenceError, ProviderServerError
from eulen.inference.runtime import InferenceRuntime
from eulen.inference.tokens import count_text

PASTE = "the quick brown fox jumps over the lazy dog " * 20_000


class Gateway:
    is_configured = True

    def __init__(self, *, failing: int | None = None, error: InferenceError | None = None) -> None:
        self.sent: list[tuple[str, ...]] = []
        self.failing = failing
        self.error = error or InferenceError("The gateway refused this one.")

    async def embed(self, texts: tuple[str, ...], **_: Any) -> Any:
        self.sent.append(texts)
        if self.failing is not None and len(self.sent) == self.failing:
            raise self.error
        bill = f"bill {len(self.sent)}"
        return SimpleNamespace(vectors=((1.0, 0.0),), as_model_calls=lambda *_a, **_k: (bill,))


def embedder(gateway: Gateway) -> Any:
    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": "a-model"})
    return build_embedder(settings, cast("InferenceRuntime", SimpleNamespace(gateway=gateway)))


async def test_ordinary_text_is_one_call_and_its_own_vector() -> None:
    gateway = Gateway()

    embedded = await embedder(gateway)("what are newton's laws?")

    assert gateway.sent == [("what are newton's laws?",)]
    assert embedded.calls == ("bill 1",)
    assert embedded.vectors == ((1.0, 0.0),)


def test_the_segment_limit_fits_the_models_context_at_the_estimates_tolerance() -> None:
    assert EMBEDDING_SEGMENT_TOKENS * INPUT_TOLERANCE <= 32_768


@pytest.mark.parametrize(
    "text",
    [
        PASTE,
        "الجملة العربية الطويلة تحتاج إلى قراءة كاملة " * 20_000,
        "x" * 400_000,
    ],
    ids=["english", "arabic", "no-word-boundary"],
)
def test_a_long_text_is_cut_into_pieces_that_fit_and_lose_nothing(text: str) -> None:
    segments = embedding_segments(text)

    assert len(segments) > 1
    assert all(count_text(segment) <= EMBEDDING_SEGMENT_TOKENS for segment in segments)
    assert all(len(segment) <= EMBEDDING_SEGMENT_CHARACTERS for segment in segments)
    assert "".join(segments) == text


def test_text_that_tokenizes_sparsely_is_cut_at_the_character_limit_the_gateway_enforces() -> None:
    sparse = " " * 300_000

    assert count_text(sparse) <= EMBEDDING_SEGMENT_TOKENS
    assert all(
        len(segment) <= EMBEDDING_SEGMENT_CHARACTERS for segment in embedding_segments(sparse)
    )


async def test_a_long_text_is_read_whole_and_every_call_reported() -> None:
    gateway = Gateway()

    embedded = await embedder(gateway)(PASTE)

    assert len(gateway.sent) == len(embedding_segments(PASTE))
    assert "".join(text for [text] in gateway.sent) == PASTE
    assert len(embedded.calls) == len(gateway.sent)
    assert embedded.vectors is not None
    assert len(embedded.vectors) == 1


async def test_a_failed_piece_reports_what_was_billed_and_makes_no_partial_vector() -> None:
    gateway = Gateway(failing=2)

    embedded = await embedder(gateway)(PASTE)

    assert embedded.vectors is None
    assert len(embedded.calls) == len(gateway.sent) - 1


async def test_a_piece_the_server_failed_is_on_the_record_at_its_upper_bound() -> None:
    """§32.110: the gateway may bill a failed request's prompt, so the failure is recorded."""
    gateway = Gateway(failing=2, error=ProviderServerError("down"))

    embedded = await embedder(gateway)(PASTE)

    assert embedded.vectors is None
    [estimate] = [call for call in embedded.calls if isinstance(call, ModelCall)]
    assert estimate.estimated
    assert estimate.input_tokens == input_bound(count_text(embedding_segments(PASTE)[1]))
    assert len(embedded.calls) == len(gateway.sent)


def test_pooling_is_a_unit_vector_weighted_by_how_much_each_piece_read() -> None:
    pooled = pooled_vector([[1.0, 0.0], [0.0, 1.0]], [3, 1])

    assert math.isclose(math.hypot(*pooled), 1.0)
    assert pooled[0] == pytest.approx(3 * pooled[1])
