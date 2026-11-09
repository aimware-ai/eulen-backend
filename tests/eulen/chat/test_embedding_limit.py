"""A student's words are embedded only up to a length with a known worst case (§32.108)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from config import Environment, load_settings
from eulen.accounts.pricing.bounds import EMBEDDING_INPUT_LIMIT
from eulen.chat.runtime import build_embedder
from eulen.inference.runtime import InferenceRuntime
from eulen.inference.tokens import count_text


class Gateway:
    is_configured = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, ...]] = []

    async def embed(self, texts: tuple[str, ...], **_: Any) -> Any:
        self.sent.append(texts)
        return SimpleNamespace(
            vectors=((0.5,),), as_model_call=lambda *_a, **_k: "the provider's bill"
        )


def embedder(gateway: Gateway) -> Any:
    settings = load_settings(Environment.TEST).model_copy(update={"embedding_model": "a-model"})
    return build_embedder(settings, cast("InferenceRuntime", SimpleNamespace(gateway=gateway)))


async def test_ordinary_text_is_embedded_and_its_call_reported() -> None:
    gateway = Gateway()

    embedded = await embedder(gateway)("what are newton's laws?")

    assert gateway.sent == [("what are newton's laws?",)]
    assert embedded.calls == ("the provider's bill",)


async def test_text_past_the_limit_never_reaches_the_provider() -> None:
    gateway = Gateway()
    paste = "the quick brown fox jumps over the lazy dog " * EMBEDDING_INPUT_LIMIT
    assert count_text(paste) > EMBEDDING_INPUT_LIMIT

    embedded = await embedder(gateway)(paste)

    assert gateway.sent == []
    assert embedded.vectors is None
    assert embedded.calls == ()
