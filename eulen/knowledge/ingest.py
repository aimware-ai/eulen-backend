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

**This process spends §18.9 Group C's largest single line, so it files it** (§25.2). The
adopted OCR engine is a hosted service billed per page, and a corpus counted in hundreds of
thousands of pages is the item that register calls largest. Until a page had a shape in the
cost ledger it reached only `BatchReport.ocr_pages` — a figure in a run log that no aggregate
could reach — and the register reported the whole line as zero.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

import httpx2

from config import get_settings
from config.base import AppSettings, ServiceRole
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import build_cost_ledger_stream
from eulen.accounts.ledger import ComputePurpose, ModelCall
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import RedisConnection
from eulen.inference.client import (
    CredentialReference,
    InferenceClient,
    InferenceError,
    ProviderRejectedRequestError,
)
from eulen.inference.runtime import CREDENTIAL_ENTRY_POINT, build_inference_client
from eulen.inference.visual_embedding import VisualEmbedder, VisualEmbeddingClient
from eulen.knowledge.corpus import (
    Embedded,
    EmbedManyFn,
    PageEmbedded,
    PageEmbedFn,
    storable_embedding,
)
from eulen.knowledge.ingestion.batch import BatchReport, BookLibraryIngestor
from eulen.knowledge.ingestion.runtime import build_ingestion_runtime
from eulen.knowledge.models import EMBEDDING_DIMENSIONS, VISUAL_EMBEDDING_DIMENSIONS
from eulen.observability import configure_observability

logger = logging.getLogger(__name__)

CAPABILITY_REFUSED: Final = 405
"""The status a visual route answers when the model accepts no image input at all."""

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 1
EXIT_UNRUNNABLE: Final = 2

EMBEDDING_BATCH: Final = 256
"""The most chunks one embeddings request carries.

**Measured on the configured route, not assumed:** it answers 1,024 inputs and refuses 2,048
with a 422 (`eval/launch/pixel_retrieval.json`). A textbook is thousands of chunks, and every
caller hands this function a whole document — so before the bound, a large book's single
request was refused, the refusal became `None`, and the book was indexed lexically only
behind one warning. 256 sits well inside the limit and keeps each request's payload bounded
whatever the chunk size.
"""


def ingest_settings() -> AppSettings:
    """Settings for this process, with the service role fixed rather than configured."""
    return get_settings().model_copy(update={"service_role": ServiceRole.INGEST})


def build_embedder(client: InferenceClient, model: str | None) -> EmbedManyFn | None:
    """How a batch of chunks becomes vectors, or `None` where nothing can make one.

    `None` rather than a function that raises, so the absence is a value the ingestor branches
    on instead of an exception every call site has to catch (§32.44). A corpus ingested without
    embeddings is a corpus §10.5's lexical arm still ranks — §11.6's degradation applied to the
    two arms rather than a run that failed.

    **Sent in `EMBEDDING_BATCH`-sized requests, and all or nothing.** A document either gets a
    vector for every chunk or none: half-embedded, its embedded chunks would outrank its own
    unembedded ones on the vector arm for no reason but which batch they fell in. A reply with
    a different number of vectors than texts is refused for the same reason — the callers zip
    vectors onto chunks, and a short reply would put every vector after the gap on the wrong
    chunk.

    **Every batch the provider answered is reported, whatever happened after it** (§18.9): a
    document whose third batch failed still paid for its first two, and the caller charges
    them to whoever caused the work.
    """
    if model is None or not client.is_configured:
        return None

    async def embed(texts: Sequence[str]) -> Embedded:
        vectors: list[list[float]] = []
        calls: list[ModelCall] = []
        try:
            for start in range(0, len(texts), EMBEDDING_BATCH):
                batch = texts[start : start + EMBEDDING_BATCH]
                started = datetime.now(UTC)
                answered = await client.embed(batch, model=model)
                calls.append(answered.as_model_call(ComputePurpose.EMBEDDING, occurred_at=started))
                if len(answered.vectors) != len(batch):
                    logger.warning(
                        "Embedding answered the wrong number of vectors; the document is "
                        "indexed lexically only",
                        extra={
                            "embedding_sent": len(batch),
                            "embedding_received": len(answered.vectors),
                        },
                    )
                    return Embedded(vectors=None, calls=tuple(calls))
                if not all(
                    storable_embedding(vector, dimensions=EMBEDDING_DIMENSIONS)
                    for vector in answered.vectors
                ):
                    # A vector the column cannot hold — a wrong length, a `NaN`, an overflow —
                    # is refused here rather than at the write, where it would abort the
                    # transaction that also holds the document's chunks
                    # (`tessera/EVALUATION.md` problem 4). All or nothing, for the reason the
                    # count check above is: half-embedded, the embedded chunks would outrank
                    # the document's own unembedded ones on the vector arm.
                    logger.warning(
                        "Embedding answered a vector this schema cannot store; the document "
                        "is indexed lexically only",
                        extra={"embedding_dimensions": EMBEDDING_DIMENSIONS},
                    )
                    return Embedded(vectors=None, calls=tuple(calls))
                vectors.extend(answered.vectors)
        except InferenceError:
            logger.warning("Embedding unavailable; the corpus is indexed lexically only")
            return Embedded(vectors=None, calls=tuple(calls))
        return Embedded(vectors=tuple(vectors), calls=tuple(calls))

    return embed


def build_page_embedder(embedder: VisualEmbedder, model: str | None) -> PageEmbedFn | None:
    """How one rendered page becomes the confirmed `visual_text` vector, or `None` where
    nothing can make one (§33.1 item 5).

    Mirrors `build_embedder`'s own shape and degradation reasoning exactly: `None` rather
    than a function that raises, so an unconfigured visual embedder is a value
    `BookLibraryIngestor` branches on, and a document ingested without page embeddings is
    a document the book library still ranks — through `VisualPageSource`'s fallback to
    the existing hybrid pipeline, §11.6's degradation applied one layer further out than
    `build_embedder`'s own lexical-only fallback.
    """
    if model is None or not embedder.is_configured:
        return None
    refused: list[str] = []

    async def embed_page(image: bytes, text: str | None) -> PageEmbedded:
        # A 405 is the route refusing image input for the model itself, not this page
        # (runs 38653681585 and 38657402822 refused every image identically). The rest
        # of this run's pages would be refused the same way, so they are not sent; the
        # next run asks again, so recovery needs no deploy.
        if refused:
            return PageEmbedded(vector=None, call=None)
        started = datetime.now(UTC)
        try:
            result = await embedder.embed_document(image=image, text=text)
        except ProviderRejectedRequestError as error:
            if error.status_code == CAPABILITY_REFUSED:
                refused.append(str(error))
                logger.error(
                    "The visual route refuses image input for this model; the run's remaining "
                    "pages are not sent and fall back to text ranking",
                    extra={"visual_model": model, "provider_refusal": str(error)},
                )
            else:
                logger.warning("Visual embedding refused; this page is not visually rankable")
            return PageEmbedded(vector=None, call=None)
        except InferenceError:
            logger.warning("Visual embedding unavailable; this page is not visually rankable")
            return PageEmbedded(vector=None, call=None)
        call = ModelCall(
            purpose=ComputePurpose.EMBEDDING,
            model_requested=model,
            model_served=model,
            occurred_at=started,
            input_tokens=result.input_tokens,
        )
        if not storable_embedding(
            result.vector, dimensions=VISUAL_EMBEDDING_DIMENSIONS, half_precision=True
        ):
            # A vector the `halfvec(2048)` column cannot hold is dropped here, and the call is
            # still reported: the page was billed whether or not its vector was usable, and a
            # page without a vector is a degradation `VisualPageSource` already handles
            # (§33.1 item 5) — the alternative is the write aborting
            # (`tessera/EVALUATION.md` problem 4).
            logger.warning(
                "A page's vector cannot be stored; the page is left visually unrankable",
                extra={"visual_model": model, "visual_dimensions": VISUAL_EMBEDDING_DIMENSIONS},
            )
            return PageEmbedded(vector=None, call=call)
        return PageEmbedded(vector=list(result.vector), call=call)

    return embed_page


async def run(settings: AppSettings) -> BatchReport:
    """One pass over the manifest (§10.3)."""
    database = Database(settings)
    storage = ObjectStorage(settings)
    client = httpx2.AsyncClient()
    inference = build_inference_client(settings)
    visual = VisualEmbeddingClient(
        base_url=settings.visual_embedding_base_url,
        model=settings.visual_embedding_model,
        credential=CredentialReference(
            entry_point=CREDENTIAL_ENTRY_POINT, read=lambda: settings.inference_api_key
        ),
        timeout_seconds=settings.visual_embedding_request_timeout_seconds,
        max_retries=settings.visual_embedding_max_retries,
        image_long_side=settings.visual_embedding_image_long_side,
        jpeg_quality=settings.visual_embedding_jpeg_quality,
        page_text_characters=settings.visual_embedding_page_text_characters,
    )
    try:
        ingestion = build_ingestion_runtime(settings, client)
        ingestor = BookLibraryIngestor(
            database=database,
            storage=storage,
            pipeline=ingestion.pipeline,
            manifest_key=ingestion.manifest_key,
            # §18.9 Group C's largest single line is billed per page by a hosted engine, and
            # this is the process that spends it — so this is the process that files it
            # (§25.2), with every embedding the textbook cost beside it. The bucket engine is
            # one this service never touches: a textbook enters the corpus for everyone, so
            # there is no student to charge and every row is streamed as Eulen's.
            metering=CreditService(
                settings,
                BucketEngine(RedisConnection(settings)),
                build_cost_ledger_stream(settings, client),
                database=database,
                overage_purchasable=False,
            ),
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            embedding_model=settings.embedding_model,
            embed=build_embedder(inference, settings.embedding_model),
            visual_model=settings.visual_embedding_model,
            embed_page=build_page_embedder(visual, settings.visual_embedding_model),
            visual_concurrency=settings.visual_embedding_ingest_concurrency,
        )
        return await ingestor.run()
    finally:
        await inference.aclose()
        await visual.aclose()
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
