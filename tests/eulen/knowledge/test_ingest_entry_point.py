"""The `ingest` process: run-and-release, and the exit codes that keep a run legible
(§30.1, §32.1, plan §0.5).

**A run against no manifest exits zero.** That is not leniency — it is plan §0.5 and §10.1.1
working: the book-library scanning operation is produced outside engineering, and an absent or
incomplete corpus is ordinary fallback rather than failure. The `ingest` image completing with
nothing ingested *is* the phase passing.

The three exit codes are separated for the reason `tools/retrieval_eval.py` separates its own:
a run that could not start and a run that started and had documents fail are different
problems with different fixes, and collapsing them would let an ingestion that silently stopped
ingesting look exactly like one that ingested everything.
"""

from __future__ import annotations

from typing import Any

import pytest

from config import Environment, load_settings
from config.base import AppSettings, ServiceRole
from eulen.inference.client import InferenceClient
from eulen.knowledge import ingest
from eulen.knowledge.ingestion.batch import BatchReport, DocumentOutcome


@pytest.fixture
def settings() -> AppSettings:
    return load_settings(Environment.TEST)


def test_the_service_role_is_a_fact_about_the_entry_point(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """The same reasoning `eulen/scheduler.py` and `eulen/worker.py` record.

    The role answers "which process emitted this log line" during an incident, which is
    exactly when nobody can check what the environment was.
    """
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    assert ingest.ingest_settings().service_role is ServiceRole.INGEST


def test_a_completed_run_exits_zero(monkeypatch: pytest.MonkeyPatch, settings: AppSettings) -> None:
    """Plan §9's last verification item, at the process boundary."""
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def empty(_settings: AppSettings) -> BatchReport:
        return BatchReport()

    monkeypatch.setattr(ingest, "run", empty)

    assert ingest.main() == ingest.EXIT_OK


def test_a_run_with_failed_documents_exits_partial(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """One book's failure never stops the corpus, and the exit code says the run was not
    clean without saying it could not happen."""
    import uuid

    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def partial(_settings: AppSettings) -> BatchReport:
        report = BatchReport()
        report.record(
            DocumentOutcome(document_id=uuid.uuid4(), status="failed", reason="parse_failed")
        )
        return report

    monkeypatch.setattr(ingest, "run", partial)

    assert ingest.main() == ingest.EXIT_PARTIAL


def test_a_run_that_could_not_start_exits_unrunnable(
    monkeypatch: pytest.MonkeyPatch, settings: AppSettings
) -> None:
    """A broken run and a failed document are different problems with different fixes."""
    monkeypatch.setattr(ingest, "get_settings", lambda: settings)

    async def unrunnable(_settings: AppSettings) -> BatchReport:
        raise RuntimeError("no database")

    monkeypatch.setattr(ingest, "run", unrunnable)

    assert ingest.main() == ingest.EXIT_UNRUNNABLE


def test_the_three_exit_codes_are_distinct() -> None:
    assert len({ingest.EXIT_OK, ingest.EXIT_PARTIAL, ingest.EXIT_UNRUNNABLE}) == 3


# ----------------------------------------------------------------- the embedder ---


def test_no_embedding_model_means_no_embedder(settings: AppSettings) -> None:
    """§32.44: a corpus ingested without embeddings is a corpus §10.5's lexical arm still
    ranks — §11.6's degradation rather than a run that failed."""
    client = InferenceClient(
        base_url=None,
        model=None,
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
    )

    assert ingest.build_embedder(client, None) is None
    assert ingest.build_embedder(client, "bge-m3") is None


async def test_an_unreachable_provider_degrades_to_no_vectors(
    settings: AppSettings,
) -> None:
    """`None` rather than a raise, so the absence is a value the ingestor branches on instead
    of an exception every call site has to catch."""
    import httpx

    def refuse(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=1.0,
        max_retries=0,
        attachment_byte_budget=1024,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )
    embed = ingest.build_embedder(client, "bge-m3")
    assert embed is not None

    assert await embed(("a chunk of a textbook",)) is None


async def test_a_reachable_provider_returns_vectors() -> None:
    """The ordinary path: §18.9 Group C's corpus embedding, batched per document."""
    import httpx

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
                    {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
                ],
                "model": "bge-m3",
                "usage": {"prompt_tokens": 4, "total_tokens": 4},
            },
        )

    client = InferenceClient(
        base_url="https://inference.test/v1",
        model="a-model",
        credential=_credential(),
        timeout_seconds=5.0,
        max_retries=0,
        attachment_byte_budget=1024,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    embed = ingest.build_embedder(client, "bge-m3")
    assert embed is not None

    vectors = await embed(("first chunk", "second chunk"))

    assert vectors == ([0.1, 0.2], [0.3, 0.4])


def _credential() -> Any:
    from eulen.inference.client import CredentialReference

    return CredentialReference(entry_point="INFERENCE_API_KEY", read=lambda: "k" * 32)
