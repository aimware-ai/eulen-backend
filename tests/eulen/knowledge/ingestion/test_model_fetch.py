"""The fetch CI makes of Docling's weights before the suite: it outlasts a refusal by rate."""

from __future__ import annotations

import time

import httpx2
import huggingface_hub
import pytest
from huggingface_hub.errors import LocalEntryNotFoundError

from tests.eulen.knowledge.ingestion import conftest

RATE_LIMIT_WINDOW_SECONDS = 300
"""Hugging Face's, which every runner behind one address shares."""

REFUSALS = [
    pytest.param(LocalEntryNotFoundError("429 Too Many Requests"), id="refused"),
    pytest.param(httpx2.ReadTimeout("the download stopped"), id="timed out"),
]


@pytest.fixture
def waited(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    monkeypatch.setattr(conftest, "docling_model_artifacts", lambda: (("a/one", "v1"),))
    return waits


@pytest.mark.parametrize("refusal", REFUSALS)
def test_two_refusals_and_then_an_answer_is_a_fetch(
    waited: list[float], monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    answers: list[Exception | None] = [refusal, refusal, None]
    asked: list[dict[str, str]] = []

    def fetch(**pair: str) -> None:
        asked.append(pair)
        if (answer := answers.pop(0)) is not None:
            raise answer

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fetch)

    conftest.fetch_docling_models()

    assert asked == [{"repo_id": "a/one", "revision": "v1"}] * 3
    assert waited == list(conftest.FETCH_WAITS_SECONDS[:2])


def test_a_refusal_that_lasts_fails_by_name_after_the_window_has_passed(
    waited: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = LocalEntryNotFoundError("429 Too Many Requests")

    def fetch(**_: str) -> None:
        raise refusal

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fetch)

    with pytest.raises(RuntimeError, match=r"a/one@v1 could not be fetched in 4 tries") as failed:
        conftest.fetch_docling_models()

    assert failed.value.__cause__ is refusal
    assert sum(waited) > RATE_LIMIT_WINDOW_SECONDS
