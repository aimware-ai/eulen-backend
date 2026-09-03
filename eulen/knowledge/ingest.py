"""The `ingest` process: the run-and-release book-library image (§10.3, §30.1, §32.1).

**Run and release, not always on.** §32.1 makes ingestion the one workload whose resource
profile, dependency weight and latency requirements differ in kind: it is bursty, heavy, and
has no latency requirement, and paying for an idle GPU-adjacent worker between scanning
batches is exactly the utilization mistake the managed-provider decision exists to avoid. So
this is an entry point that does its work and exits, not a worker that waits for a queue.

**A run against no manifest is a successful run** (plan §0.5). The scanning operation is an
external dependency produced outside engineering, and §10.1.1's source-priority hierarchy makes
an absent or incomplete book library ordinary fallback rather than failure. This exits zero
having ingested nothing, and that is the phase passing.

**Three exit codes, deliberately distinct.** Zero is a completed run; two is a run that could
not start — no database, no storage, no engine — and one is a run that started and had
documents fail. Collapsing them would let an ingestion that silently stopped ingesting look
exactly like one that ingested everything, which is the same failure `tools/retrieval_eval.py`
separates its own codes to prevent.

**`SERVICE_ROLE` is fixed here rather than configured**, the same reasoning `eulen/scheduler.py`
and `eulen/worker.py` record: the role answers "which process emitted this log line" during an
incident, which is exactly when nobody can check what the environment was.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Sequence
from typing import Final

import httpx2

from config import get_settings
from config.base import AppSettings, ServiceRole
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.inference.client import InferenceClient, InferenceError
from eulen.inference.runtime import build_inference_client
from eulen.knowledge.corpus import EmbedManyFn
from eulen.knowledge.ingestion.batch import BatchReport, BookLibraryIngestor
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.observability import configure_observability

logger = logging.getLogger(__name__)

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 1
EXIT_UNRUNNABLE: Final = 2


def ingest_settings() -> AppSettings:
    """Settings for this process, with the service role fixed rather than configured."""
    return get_settings().model_copy(update={"service_role": ServiceRole.INGEST})


def build_embedder(client: InferenceClient, model: str | None) -> EmbedManyFn | None:
    """How a batch of chunks becomes vectors, or `None` where nothing can make one.

    `None` rather than a function that raises, so the absence is a value the ingestor branches
    on instead of an exception every call site has to catch (§32.44). A corpus ingested without
    embeddings is a corpus §10.5's lexical arm still ranks — §11.6's degradation applied to the
    two arms rather than a run that failed.
    """
    if model is None or not client.is_configured:
        return None

    async def embed(texts: Sequence[str]) -> tuple[list[float], ...] | None:
        try:
            return await client.embed(texts, model=model)
        except InferenceError:
            logger.warning("Embedding unavailable; the corpus is indexed lexically only")
            return None

    return embed


async def run(settings: AppSettings) -> BatchReport:
    """One pass over the manifest (§10.3)."""
    database = Database(settings)
    storage = ObjectStorage(settings)
    client = httpx2.AsyncClient()
    inference = build_inference_client(settings)
    try:
        ingestion = build_ingestion_runtime(settings, client)
        ingestor = BookLibraryIngestor(
            database=database,
            storage=storage,
            pipeline=ingestion.pipeline,
            manifest_key=ingestion.manifest_key,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            embedding_model=settings.embedding_model,
            embed=build_embedder(inference, settings.embedding_model),
        )
        return await ingestor.run()
    finally:
        await inference.aclose()
        await client.aclose()
        await database.dispose()


def main() -> int:
    """`python -m eulen.knowledge.ingest` (§30.1)."""
    settings = ingest_settings()
    configure_observability(settings)
    logger.info("Book-library ingestion starting")

    try:
        report = asyncio.run(run(settings))
    except Exception:
        logger.exception("Book-library ingestion could not run")
        return EXIT_UNRUNNABLE

    return EXIT_PARTIAL if report.failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
