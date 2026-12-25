"""§33.1 item 5: pixel-space retrieval as a ranking signal, measured over book-length
documents in both languages (§33.1, §22.1, `EULEN_REPO_RESEARCH_SYNTHESIS.md` §2.13).

```
uv run --env-file .env --group ingest python -m tools.pixel_retrieval --corpus eval/pixel/books-v1
```

`--env-file` because this reads `DATABASE_URL`, `MODEL_GATEWAY_BASE_URL`, `MODEL_GATEWAY_API_KEY`,
`EMBEDDING_MODEL` and the OCR settings, and §21.1 has the settings layer read the environment and
never a file on disk — so putting `.env` *into* the environment is the operator's job, not the
application's.

**What is compared.** Every arm ranks the *pages* of the whole corpus — every document, both
languages together, as the book library holds them — for a query a person wrote, and is
scored against the pages that answer it (`tools/pixel_corpus.py`).

- **`text` — the shipped pipeline, not a model of it.** Each PDF goes through the production
  ingestion `Pipeline` (sanitise, branch, Docling, OCR where a page has no text layer, chunk),
  is written through `BookLibraryIngestor._write` — the batch path's own write, embeddings and
  all — into a scratch database, and is searched through `library.book_library`, the rung a
  turn consults, with the deployment's candidate limit, relevance floor and reranker. A passage
  ranking becomes a page ranking in the order its pages first appear.
- **`visual` — pixels ranked by a visual embedder.** Every page is rendered by the same
  `render_pages` the pipeline uses, at the same 200 DPI, and embedded on the model gateway by
  `cohere/embed-5-fast` as a `search_document`; the query is embedded as a `search_query`, the
  retrieval role the gateway's route takes (`eulen.inference.visual_embedding`). The committed
  result (`eval/launch/pixel_retrieval.json`) was measured with
  `nvidia/llama-nemotron-embed-vl-1b-v2` on the previous provider; the page embedder was
  replaced on 2026-11-07 and selected by desk evaluation, so a run now is the re-evaluation that
  selection requires before the stage is enabled.
- **`visual+text` — the model's recommended document form**: the page image and the page's
  own extracted text, embedded together. It is still a visual arm; it simply does not throw
  away the text the pipeline already has.
- **`fusion` and `fusion+text` — the hybrid §33.1 item 5 describes**: the text arm and a
  visual arm combined by reciprocal-rank fusion. Pixels rank; OCR text is still what is quoted
  and what the text-only served model reads, so §10.12's citation contract is untouched.

**The decision rule was fixed before any result existed**, because a rule chosen after reading
the table is a rule chosen by it. A visual signal is adopted only if `fusion` beats `text` on
nDCG@10 over the whole corpus with a 95% interval that excludes zero, **and** neither
language is significantly worse — §22.1 makes the two equal, so a gain bought with an Arabic
loss is not a gain. Intervals come from a cluster bootstrap that resamples whole *documents*,
because the queries of one book are not independent draws and treating them as such would
report intervals narrower than the evidence supports.

**Everything expensive is cached** under `<corpus>/cache/` — each document's extraction, its
chunk vectors, and its page vectors — so a re-run spends only the query embeddings.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import math
import statistics
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx2
import numpy as np

from eulen.accounts.ledger import ComputePurpose
from eulen.accounts.pricing.catalog import default_catalog, served_by
from eulen.accounts.pricing.vendors import Vendor
from eulen.inference.visual_embedding import provider_input_type
from eulen.knowledge.corpus import Embedded, EmbedManyFn, build_embedder
from eulen.knowledge.models import EMBEDDING_DIMENSIONS, VISUAL_EMBEDDING_DIMENSIONS

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

VISUAL_MODEL: Final = "cohere/embed-5-fast"
VISUAL_USD_PER_TOKEN: Final = Decimal("0.422") / Decimal(1_000_000)
VISUAL_ROUTE: Final = "https://openrouter.ai/api/v1/embeddings"
"""The gateway's embeddings route, which takes a page as one multimodal input."""

IMAGE_LONG_SIDE: Final = 1536
"""The largest side a page is sent at, as the committed result sent it: the previous model
tiled an image into at most six 512-pixel tiles plus a thumbnail, so detail beyond this was
discarded by the model itself. Kept so a re-run is comparable with that result."""

JPEG_QUALITY: Final = 90
PAGE_TEXT_CHARACTERS: Final = 8_000
"""Page text sent beside the image in `visual+text`, as the committed result sent it: sized
for the previous model's 10,240-token context. The current page embedder's context is 128,000
tokens, so this bound is a comparability choice now rather than a ceiling."""

CONCURRENCY: Final = 8
RENDER_BATCH: Final = 16
"""Pages rendered at a time. A 900-page textbook rendered at once at 200 DPI is gigabytes of
PNG in memory; the pipeline's own batch path can afford that, this laptop-scale run cannot."""

WANTED_PASSAGES: Final = 50
"""How many passages the text arm is asked for — the rung's own candidate limit — so it
returns a full ranking rather than the eight a turn keeps."""

RANKING_DEPTH: Final = 50
"""How deep a visual ranking is kept, which is the text arm's own candidate limit.

Symmetry, not economy: fusing a fifty-candidate ranking with one that runs to every page of
the corpus would let the visual arm contribute candidates at depths the text arm was never
asked for. Every metric here reads the top ten.
"""

PRODUCT_PASSAGES: Final = 8
"""`retrieval_top_k`: the passages a turn actually keeps. Reported beside the page metrics
as the product's own operating point."""

KS: Final = (1, 5, 10)
NDCG_K: Final = 10
RRF_K: Final = 60
BOOTSTRAP: Final = 10_000
SEED: Final = 20260911

ARMS: Final = ("text", "visual", "visual+text", "fusion", "fusion+text")

PageKey = tuple[str, int]


# ------------------------------------------------------------------- the metrics ---


def recall_at(ranking: Sequence[PageKey], relevant: dict[PageKey, int], k: int) -> float:
    """The share of the relevant pages found in the top `k`."""
    if not relevant:
        return 0.0
    return len(set(ranking[:k]) & relevant.keys()) / len(relevant)


def ndcg_at(ranking: Sequence[PageKey], relevant: dict[PageKey, int], k: int) -> float:
    """Graded nDCG at `k`: ViDoRe grades a page 1 or 2, TyDi's pages are all 1."""
    if not relevant:
        return 0.0
    gains = [relevant.get(page, 0) for page in ranking[:k]]
    ideal = sorted(relevant.values(), reverse=True)[:k]
    dcg = sum(gain / math.log2(position + 2) for position, gain in enumerate(gains))
    best = sum(gain / math.log2(position + 2) for position, gain in enumerate(ideal))
    return dcg / best if best else 0.0


def fuse(rankings: Sequence[Sequence[PageKey]], *, k: int = RRF_K) -> list[PageKey]:
    """Reciprocal-rank fusion: the standard way to combine rankings whose scores are on
    unrelated scales, with no weight to tune on the evaluation itself."""
    scores: dict[PageKey, float] = defaultdict(float)
    for ranking in rankings:
        for position, page in enumerate(ranking):
            scores[page] += 1.0 / (k + position + 1)
    return sorted(scores, key=lambda page: (-scores[page], page))


def pages_in_order(passages: Sequence[tuple[str, int | None]]) -> list[PageKey]:
    """A passage ranking as a page ranking: each page where it first appears."""
    seen: dict[PageKey, None] = {}
    for document, page in passages:
        if page is not None:
            seen.setdefault((document, page), None)
    return list(seen)


def cluster_bootstrap(
    values: Sequence[float], clusters: Sequence[str], *, rounds: int = BOOTSTRAP, seed: int = SEED
) -> tuple[float, float, float]:
    """Mean and 95% interval of `values`, resampling whole clusters (documents).

    Queries over one book share its layout, its vocabulary and its annotator, so they are
    not independent; resampling them one by one would report an interval narrower than the
    evidence. Resampling documents keeps each book's queries together.
    """
    if not values:
        return 0.0, 0.0, 0.0
    groups: dict[str, list[float]] = defaultdict(list)
    for value, cluster in zip(values, clusters, strict=True):
        groups[cluster].append(value)
    sums = np.array([sum(group) for group in groups.values()])
    counts = np.array([len(group) for group in groups.values()])
    generator = np.random.default_rng(seed)
    picks = generator.integers(0, len(sums), size=(rounds, len(sums)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    low, high = np.percentile(means, [2.5, 97.5])
    return float(np.mean(values)), float(low), float(high)


# ---------------------------------------------------------------------- the corpus ---


@dataclass(frozen=True, slots=True)
class Document:
    id: str
    language: str
    title: str
    kind: str
    pdf: Path
    sha256: str
    pages: int

    @property
    def uuid(self) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"eulen-pixel-document:{self.id}")


@dataclass(frozen=True, slots=True)
class Query:
    id: str
    language: str
    text: str
    evidence: tuple[str, ...]
    relevant: dict[PageKey, int]
    source: str

    @property
    def slice(self) -> str:
        """`en-books` (ViDoRe), `ar-wiki`, or the `en-wiki` control (TyDi)."""
        return f"{self.language}-{'books' if self.source.startswith('vidore') else 'wiki'}"

    @property
    def visual_evidence(self) -> bool:
        """Whether the answer is in a table, chart, infographic or image — the content class
        PixelRAG's gain is concentrated in."""
        return any(kind != "text" for kind in self.evidence)


def load_corpus(directory: Path) -> tuple[list[Document], list[Query], dict[str, Any]]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    documents = [
        Document(
            id=item["id"],
            language=item["language"],
            title=item["title"],
            kind=item["kind"],
            pdf=directory / item["pdf"],
            sha256=item["sha256"],
            pages=int(item["pages"]),
        )
        for item in manifest["documents"]
    ]
    queries = [
        Query(
            id=item["id"],
            language=item["language"],
            text=item["text"],
            evidence=tuple(item["evidence"]),
            relevant={
                (r["document"], int(r["page"])): int(r.get("grade", 1)) for r in item["relevant"]
            },
            source=item["source"]["dataset"],
        )
        for item in manifest["queries"]
    ]
    return documents, queries, manifest


# ---------------------------------------------------------------- the text arm ---


@dataclass(slots=True)
class Tally:
    """One arm's provider-reported embedding usage, as the run's own report states it.

    Kept beside `tools/spend.py`'s recorder rather than derived from it, because the report
    states each arm's tokens separately and the ledger row carries only the activity's total.
    """

    calls: int = 0
    tokens: int = 0

    def add(self, tokens: int) -> None:
        self.calls += 1
        self.tokens += tokens


def _cache(directory: Path, *parts: str) -> Path:
    path = directory.joinpath("cache", *parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def dump_extraction(extraction: Any) -> dict[str, Any]:
    """What the rest of the run reads from an extraction, as JSON.

    JSON rather than a pickle: a cache directory is exactly the kind of thing that gets copied
    between machines, and unpickling one executes whatever it contains.
    """
    return {
        "engine": extraction.document.engine,
        "born_digital": extraction.document.born_digital,
        "page_count": extraction.document.page_count,
        "ocr_pages": list(extraction.ocr_pages),
        "pages": [
            {"number": page.number, "confidence": page.confidence, "text": page.text}
            for page in extraction.document.pages
        ],
        "chunks": [
            {
                "text": chunk.text,
                "order_index": chunk.order_index,
                "page": chunk.page,
                "bbox": chunk.bbox.as_json() if chunk.bbox is not None else None,
                "flags": list(chunk.flag_values),
            }
            for chunk in extraction.chunks
        ],
    }


def load_extraction(stored: dict[str, Any]) -> Any:
    """A cached extraction as the production types `_write` and the visual arm read."""
    from eulen.knowledge.geometry import Rect
    from eulen.knowledge.ingestion import registry
    from eulen.knowledge.ingestion.chunking import Chunk
    from eulen.knowledge.ingestion.parsers import ParsedBlock, ParsedDocument, ParsedPage
    from eulen.knowledge.ingestion.pipeline import Extraction
    from eulen.knowledge.ingestion.quality import QualityFlag

    entry = registry.by_mime("application/pdf")
    if entry is None:  # pragma: no cover — the registry always accepts PDF
        raise LookupError("The accepted-type registry has no PDF entry.")
    document = ParsedDocument(
        pages=tuple(
            ParsedPage(
                number=page["number"],
                confidence=page["confidence"],
                blocks=(ParsedBlock(text=page["text"]),) if page["text"] else (),
            )
            for page in stored["pages"]
        ),
        engine=stored["engine"],
        born_digital=stored["born_digital"],
        page_count=stored["page_count"],
    )
    chunks = tuple(
        Chunk(
            text=chunk["text"],
            order_index=chunk["order_index"],
            page=chunk["page"],
            bbox=Rect.from_json(chunk["bbox"]) if chunk["bbox"] is not None else None,
            quality_flags=tuple(QualityFlag(flag) for flag in chunk["flags"]),
        )
        for chunk in stored["chunks"]
    )
    # A cached extraction is rehydrated from its chunks alone; the bytes it was read from are
    # in the corpus directory, and nothing this harness does with it reads them again.
    return Extraction(
        document=document,
        chunks=chunks,
        entry=entry,
        source=b"",
        ocr_pages=tuple(stored["ocr_pages"]),
    )


def extract(
    documents: Sequence[Document],
    directory: Path,
    pipeline: Any,
    *,
    skip_needing_ocr: bool = False,
) -> dict[str, Any]:
    """Each PDF through the production pipeline, once; cached by content digest."""
    from eulen.knowledge.ingestion.batch import PDF_MIME
    from eulen.knowledge.ingestion.parsers import DocumentParseError

    extractions: dict[str, Any] = {}
    for document in documents:
        path = _cache(directory, "extract", f"{document.id}.{document.sha256[:12]}.json")
        if path.exists():
            extractions[document.id] = load_extraction(json.loads(path.read_text(encoding="utf-8")))
            continue
        started = time.monotonic()
        try:
            extraction = pipeline.extract(
                document.pdf.read_bytes(), declared_mime=PDF_MIME, language=document.language
            )
        except DocumentParseError as failure:
            if not skip_needing_ocr:
                raise
            sys.stdout.write(f"skipped {document.id}: {type(failure).__name__}: {failure}\n")
            continue
        path.write_text(
            json.dumps(dump_extraction(extraction), ensure_ascii=False), encoding="utf-8"
        )
        extractions[document.id] = extraction
        sys.stdout.write(
            f"extracted {document.id}: {document.pages} pages, {len(extraction.chunks)} chunks, "
            f"{len(extraction.ocr_pages)} OCR pages, {time.monotonic() - started:.0f}s\n"
        )
        sys.stdout.flush()
    return extractions


def page_texts(extraction: Any) -> dict[int, str]:
    """What the pipeline read on each page, as the text that goes beside its image."""
    texts: dict[int, list[str]] = defaultdict(list)
    for page in extraction.document.pages:
        for block in page.blocks:
            if block.text.strip():
                texts[page.number].append(block.text.strip())
    return {number: "\n".join(parts) for number, parts in texts.items()}


def cached_embedder(directory: Path, embed: EmbedManyFn) -> EmbedManyFn:
    """The production embedder, behind a cache keyed by the chunks' own text.

    The vectors are the provider's either way; the cache only stops a re-run paying for the
    same thousands of chunks twice. A cached batch made no call, so it reports none.
    """

    async def cached(texts: Sequence[str]) -> Embedded:
        digest = hashlib.sha256("\x1f".join(texts).encode("utf-8")).hexdigest()[:24]
        path = _cache(directory, "chunk-vectors", f"{digest}.npy")
        if path.exists():
            return Embedded(vectors=tuple(row.tolist() for row in np.load(path)), calls=())
        embedded = await embed(texts)
        if embedded.vectors is None:
            raise RuntimeError(
                "The text arm could not embed a document; a lexical-only text arm is not the "
                "shipped pipeline, so the run stops rather than measuring it."
            )
        np.save(path, np.asarray(embedded.vectors, dtype=np.float32))
        return embedded

    return cached


def _dump_page(page: Any) -> dict[str, Any]:
    """One OCR page with every field the engine returned — nothing a cached run could lose."""
    return {
        "number": page.number,
        "confidence": page.confidence,
        "replacement_ratio": page.replacement_ratio,
        "blocks": [
            {
                "text": block.text,
                "kind": block.kind.value,
                "page": block.page,
                "bbox": block.bbox.as_json() if block.bbox is not None else None,
                "confidence": block.confidence,
            }
            for block in page.blocks
        ],
    }


def _load_page(stored: dict[str, Any], *, number: int) -> Any:
    """A stored OCR page, renumbered to the page it is being reused for.

    An identical rendered image can recur at another page number — a blank verso, a repeated
    form — and the engine sets a block's `page` to the page it read, so reuse must too.
    """
    from eulen.knowledge.geometry import Rect
    from eulen.knowledge.ingestion.parsers import BlockKind, ParsedBlock, ParsedPage

    return ParsedPage(
        number=number,
        confidence=stored["confidence"],
        replacement_ratio=stored["replacement_ratio"],
        blocks=tuple(
            ParsedBlock(
                text=block["text"],
                kind=BlockKind(block["kind"]),
                page=number if block["page"] is not None else None,
                bbox=Rect.from_json(block["bbox"]) if block["bbox"] is not None else None,
                confidence=block["confidence"],
            )
            for block in stored["blocks"]
        ),
    )


class CachedOcr:
    """The configured OCR engine, unchanged, behind a per-page cache and a usage ledger.

    **A billed page is never billed twice.** The pipeline caches per *document*, so a failure
    on the 140th OCR page of a 143-page manual would otherwise pay for all 143 again on the
    re-run. This caches each page's result by the SHA-256 of the rendered image — rendering is
    deterministic, so the same page yields the same key — and calls the engine one page at a
    time, which is exactly what the engine does internally, so the result is identical.

    Every page the engine is actually asked for is appended to `cache/ocr-ledger.jsonl` as
    `billed` or `failed`, with its latency: the run's OCR usage and cost are read from that
    ledger rather than estimated.
    """

    def __init__(self, engine: Any, directory: Path) -> None:
        self.engine = engine
        self.directory = directory
        self.ledger = _cache(directory, "ocr-ledger.jsonl")
        self.hits = 0

    @property
    def name(self) -> str:
        return str(self.engine.name)

    def available(self) -> bool:
        return bool(self.engine.available())

    def handles_handwriting(self) -> bool:
        return bool(self.engine.handles_handwriting())

    def _record(self, **event: Any) -> None:
        event["at"] = datetime.now(UTC).isoformat(timespec="seconds")
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")

    def recognise(self, images: Sequence[Any], *, language: str | None = None) -> Any:
        from eulen.knowledge.ingestion.parsers import ParsedDocument

        pages: list[Any] = []
        warnings: list[str] = []
        for image in images:
            key = hashlib.sha256(image.content).hexdigest()
            path = _cache(self.directory, "ocr-pages", f"{key}.json")
            if path.exists():
                stored = json.loads(path.read_text(encoding="utf-8"))
                pages.append(_load_page(stored["page"], number=image.number))
                warnings.extend(stored["warnings"])
                self.hits += 1
                continue
            started = time.monotonic()
            try:
                document = self.engine.recognise((image,), language=language)
            except Exception as error:
                self._record(
                    outcome="failed",
                    page_sha256=key,
                    seconds=round(time.monotonic() - started, 2),
                    error=str(error),
                )
                raise
            self._record(
                outcome="billed", page_sha256=key, seconds=round(time.monotonic() - started, 2)
            )
            page = document.pages[0]
            path.write_text(
                json.dumps({"page": _dump_page(page), "warnings": list(document.warnings)}),
                encoding="utf-8",
            )
            pages.append(page)
            warnings.extend(document.warnings)
        return ParsedDocument(
            pages=tuple(pages),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
            warnings=tuple(dict.fromkeys(warnings)),
        )


class NoReadingOcr:
    """Stands where no OCR engine is configured: a page with no text layer stays unread.

    So the pipeline can process a document some of whose pages are scanned. Those pages keep
    their place in the corpus, which is fair to no arm's advantage: the text arm cannot find them
    and a visual arm can only be distracted by them. A query answered on such a page is not
    scored (`scoreable_queries`), because the text arm would have no way to answer it.
    """

    name = "none"

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(self, images: Sequence[Any], *, language: str | None = None) -> Any:
        from eulen.knowledge.ingestion.parsers import ParsedDocument, ParsedPage

        return ParsedDocument(
            pages=tuple(ParsedPage(number=image.number) for image in images),
            engine=self.name,
            born_digital=False,
            page_count=len(images),
        )


def scoreable_queries(queries: Sequence[Query], unread: Collection[PageKey]) -> list[Query]:
    """The queries none of whose relevant pages went unread."""
    return [query for query in queries if not any(page in unread for page in query.relevant)]


def with_cached_ocr(pipeline: Any, directory: Path) -> Any:
    """Put the page cache in front of a pipeline's OCR engine, once."""
    engine = getattr(pipeline, "_ocr", None)
    if engine is not None and not isinstance(engine, CachedOcr):
        pipeline._ocr = CachedOcr(engine, directory)
    return pipeline


def ocr_usage(directory: Path) -> dict[str, Any]:
    """This corpus's OCR usage and cost, read from the ledger rather than estimated.

    `failed_calls` are counted apart: a refused submission (a 403 or 429) is not billed, so
    they are not priced — they are reported because an unexpected number of them is the first
    sign of a run spending retries it did not need.
    """
    path = directory / "cache" / "ocr-ledger.jsonl"
    events = (
        [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        if path.exists()
        else []
    )
    billed = sum(1 for event in events if event["outcome"] == "billed")
    # Priced by the catalog's S0 `prebuilt-layout` rate — the one `azure_ocr.py` calls — so
    # this run's figure and the product's are one arithmetic. Pages read while the account
    # was on the free F0 tier cost nothing; only pages the ledger records as billed count.
    price = default_catalog().vendor_price(Vendor.AZURE_DOCUMENT_INTELLIGENCE, datetime.now(UTC))
    return {
        "billed_pages": billed,
        "failed_calls": sum(1 for event in events if event["outcome"] == "failed"),
        "price_version": price.version,
        "cost_usd": str(price.cost_usd(billed).quantize(Decimal("0.0001"))),
        "ledger": "cache/ocr-ledger.jsonl",
    }


async def text_rankings(
    documents: Sequence[Document],
    queries: Sequence[Query],
    extractions: dict[str, Any],
    directory: Path,
    settings: Any,
    tally: Tally,
    spend: Any,
    pipeline: Any,
) -> tuple[dict[str, list[PageKey]], dict[str, list[PageKey]]]:
    """Index the corpus through the batch path's own write, then ask the rung each query."""
    from eulen.data.engine import Database
    from eulen.data.objects import ObjectStorage
    from eulen.inference.client import CredentialReference, InferenceClient
    from eulen.inference.runtime import GATEWAY_CREDENTIAL_ENTRY_POINT
    from eulen.knowledge import library, rerank
    from eulen.knowledge.ingestion.batch import BookLibraryIngestor
    from eulen.knowledge.ingestion.manifest import ManifestEntry
    from eulen.knowledge.sources import SourceRequest
    from tools.scratch import ScratchDatabase
    from tools.spend import Usage as SpendUsage

    async def count(response: httpx2.Response) -> None:
        if response.request.url.path.endswith("/embeddings") and response.status_code == 200:
            await response.aread()
            tokens = int(response.json().get("usage", {}).get("prompt_tokens", 0))
            tally.add(tokens)
            await spend.record(
                SpendUsage(input_tokens=tokens),
                purpose=ComputePurpose.EMBEDDING,
                model=settings.embedding_model,
            )

    client = InferenceClient(
        base_url=settings.model_gateway_base_url,
        model=settings.embedding_model,
        max_output_tokens={},
        credential=CredentialReference(
            entry_point=GATEWAY_CREDENTIAL_ENTRY_POINT,
            read=lambda: settings.model_gateway_api_key,
        ),
        timeout_seconds=settings.inference_request_timeout_seconds,
        max_retries=settings.inference_max_retries,
        attachment_byte_budget=settings.inference_attachment_byte_budget,
        context_window_tokens=settings.inference_context_window_tokens,
        http_client=httpx2.AsyncClient(event_hooks={"response": [count]}, timeout=120),
    )
    embed = build_embedder(client, settings.embedding_model)
    if embed is None:
        raise RuntimeError("EMBEDDING_MODEL is not configured, so the text arm cannot run.")

    scratch_database = ScratchDatabase(settings.database_url, prefix="eulen_pixel")
    await scratch_database.create()
    database = Database(settings.model_copy(update={"database_url": scratch_database.url}))
    try:
        ingestor = BookLibraryIngestor(
            database=database,
            storage=ObjectStorage(settings),
            pipeline=pipeline,
            manifest_key="",
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            embedding_model=settings.embedding_model,
            embed=cached_embedder(directory, embed),
        )
        cleared = datetime.now(UTC)
        for document in documents:
            await ingestor._write(
                ManifestEntry(
                    document_id=document.uuid,
                    storage_key="",
                    title=document.title,
                    language=document.language,
                    licence_cleared_at=cleared,
                    content_sha256=document.sha256,
                ),
                extractions[document.id],
                digest=document.sha256,
            )

        rung = library.book_library(
            database=database,
            # The text baseline's own pipeline, unchanged. It deliberately does not reach the
            # hosted rerank route the shipped pipeline may configure (§33.1 item 5's confirmatory
            # pre-registration: "do not silently substitute a materially different retrieval
            # method"), so it builds only the local/absent forms of the stage.
            reranker=rerank.build(model=None),
            embedding_model=settings.embedding_model,
            english_configuration=settings.retrieval_text_search_config_en,
            arabic_configuration=settings.retrieval_text_search_config_ar,
            candidate_limit=settings.retrieval_candidate_limit,
            relevance_floor=settings.retrieval_relevance_floor,
            # An experiment, not a student's action: no rerank charge is attributed.
            metering=None,
        )
        by_uuid = {document.uuid: document.id for document in documents}
        full: dict[str, list[PageKey]] = {}
        product: dict[str, list[PageKey]] = {}
        for query in queries:
            vector = (
                await client.embed(
                    [query.text],
                    model=settings.embedding_model,
                    dimensions=EMBEDDING_DIMENSIONS,
                )
            ).vectors[0]
            outcome = await rung.search(
                SourceRequest(
                    query=query.text,
                    language=query.language,
                    embedding=tuple(vector),
                    wanted=WANTED_PASSAGES,
                    deadline_seconds=120.0,
                )
            )
            passages = [(by_uuid[p.document_id], p.page) for p in outcome.passages]
            full[query.id] = pages_in_order(passages)
            product[query.id] = pages_in_order(passages[:PRODUCT_PASSAGES])
        if not any(full.values()):
            raise RuntimeError("The text arm retrieved nothing for any query; it did not run.")
        return full, product
    finally:
        await database.dispose()
        await scratch_database.drop()
        await client.aclose()


# -------------------------------------------------------------- the visual arms ---


def jpeg(png: bytes) -> str:
    """A rendered page, bounded to what the model can use, as a data URI."""
    from PIL import Image

    image = Image.open(io.BytesIO(png)).convert("RGB")
    image.thumbnail((IMAGE_LONG_SIDE, IMAGE_LONG_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def document_message(image_uri: str, text: str | None) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": image_uri}}]
    if text:
        content.append({"type": "text", "text": text[:PAGE_TEXT_CHARACTERS]})
    return {"role": "document", "content": content}


def query_message(text: str) -> dict[str, Any]:
    return {"role": "query", "content": [{"type": "text", "text": text}]}


@dataclass
class VisualClient:
    """The current multimodal embedding contract, one role-labelled input per call."""

    http: httpx2.AsyncClient
    key: str
    spend: Any
    tally: Tally = field(default_factory=Tally)
    latencies: list[float] = field(default_factory=list)
    gate: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(CONCURRENCY))
    budget_usd: Decimal | None = None
    billed_tokens: int = 0

    async def embed(self, message: dict[str, Any], *, attempts: int = 4) -> np.ndarray:
        from tools.spend import Usage as SpendUsage

        async with self.gate:
            for attempt in range(1, attempts + 1):
                started = time.monotonic()
                response = await self.http.post(
                    VISUAL_ROUTE,
                    headers={"Authorization": f"Bearer {self.key}"},
                    json={
                        "model": VISUAL_MODEL,
                        "input": [{"content": message["content"]}],
                        "input_type": provider_input_type(message["role"]),
                        "dimensions": VISUAL_EMBEDDING_DIMENSIONS,
                        "encoding_format": "float",
                    },
                )
                if response.status_code == 200:
                    body = response.json()
                    self.latencies.append(time.monotonic() - started)
                    usage = body.get("usage")
                    tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                    if (
                        type(tokens) is not int
                        or tokens < 0
                        or not served_by(VISUAL_MODEL, body.get("model"))
                    ):
                        raise ValueError(
                            "Visual evaluation requires exact model and usage receipts."
                        )
                    self.tally.add(tokens)
                    await self.spend.record(
                        SpendUsage(input_tokens=tokens),
                        purpose=ComputePurpose.EMBEDDING,
                        model=VISUAL_MODEL,
                    )
                    self.billed_tokens += tokens
                    spent = VISUAL_USD_PER_TOKEN * self.billed_tokens
                    if self.budget_usd is not None and spent > self.budget_usd:
                        raise RuntimeError(f"Spent ${spent}, past the ${self.budget_usd} cap.")
                    [item] = body["data"]
                    if type(item.get("index")) is not int or item["index"] != 0:
                        raise ValueError("Visual evaluation requires the original input index.")
                    vector = np.asarray(item["embedding"], dtype=np.float32)
                    if vector.ndim != 1 or not np.isfinite(vector).all() or not vector.any():
                        raise ValueError("Visual evaluation requires a finite nonzero vector.")
                    return vector
                if response.status_code in (429, 500, 502, 503, 504) and attempt < attempts:
                    await asyncio.sleep(2**attempt)
                    continue
                raise RuntimeError(
                    f"{VISUAL_MODEL} answered {response.status_code}: {response.text[:200]}"
                )
        raise AssertionError("unreachable")


async def page_vectors(
    documents: Sequence[Document],
    extractions: dict[str, Any],
    directory: Path,
    client: VisualClient,
    *,
    with_text: bool,
) -> dict[PageKey, np.ndarray]:
    """Every page of every document, embedded; cached per document and variant."""
    from eulen.knowledge.ingestion.render import render_pages

    variant = "image-text" if with_text else "image"
    vectors: dict[PageKey, np.ndarray] = {}
    for document in documents:
        path = _cache(
            directory, "page-vectors", variant, f"{document.id}.{document.sha256[:12]}.npz"
        )
        if path.exists():
            stored = np.load(path)
            for number, vector in zip(stored["pages"], stored["vectors"], strict=True):
                vectors[(document.id, int(number))] = vector
            continue
        data = document.pdf.read_bytes()
        texts = page_texts(extractions[document.id]) if with_text else {}
        numbers: list[int] = []
        rows: list[np.ndarray] = []
        for start in range(1, document.pages + 1, RENDER_BATCH):
            images = render_pages(
                data, pages=range(start, min(start + RENDER_BATCH, document.pages + 1))
            )
            embedded = await asyncio.gather(
                *(
                    client.embed(document_message(jpeg(image.content), texts.get(image.number)))
                    for image in images
                )
            )
            numbers.extend(image.number for image in images)
            rows.extend(embedded)
        np.savez(path, pages=np.asarray(numbers), vectors=np.stack(rows))
        vectors.update(
            {(document.id, number): row for number, row in zip(numbers, rows, strict=True)}
        )
        sys.stdout.write(f"embedded {variant} {document.id}: {len(numbers)} pages\n")
        sys.stdout.flush()
    return vectors


@dataclass(frozen=True, slots=True)
class PageIndex:
    """Every page of the corpus as one normalised matrix, built once.

    Once rather than per query: the corpus is thousands of pages and the run asks it a
    thousand questions, and renormalising the same matrix for each of them is the same
    arithmetic a thousand times over for the same answer.
    """

    keys: tuple[PageKey, ...]
    matrix: np.ndarray

    @classmethod
    def of(cls, pages: dict[PageKey, np.ndarray]) -> PageIndex:
        keys = tuple(pages)
        matrix = np.stack([pages[key] for key in keys])
        return cls(keys=keys, matrix=matrix / np.linalg.norm(matrix, axis=1, keepdims=True))

    def rank(self, query: np.ndarray, *, depth: int = RANKING_DEPTH) -> list[PageKey]:
        """The `depth` best pages for one query, by cosine, ties broken by page order."""
        scores = self.matrix @ (query / np.linalg.norm(query))
        order = np.lexsort((np.arange(len(self.keys)), -scores))[:depth]
        return [self.keys[i] for i in order]


# ------------------------------------------------------------------ the report ---


def score(ranking: Sequence[PageKey], query: Query) -> dict[str, float]:
    row = {f"recall@{k}": recall_at(ranking, query.relevant, k) for k in KS}
    row[f"ndcg@{NDCG_K}"] = ndcg_at(ranking, query.relevant, NDCG_K)
    return row


def summarise(
    rows: dict[str, dict[str, dict[str, float]]], queries: Sequence[Query]
) -> dict[str, Any]:
    """Each arm's metrics with document-cluster intervals, and each arm's difference from
    `text` with its own interval — the comparison the decision rule reads."""
    clusters = [next(iter(query.relevant))[0] for query in queries]
    out: dict[str, Any] = {"queries": len(queries), "documents": len(set(clusters))}
    for arm in rows:
        out[arm] = {}
        for metric in rows[arm][queries[0].id] if queries else ():
            values = [rows[arm][query.id][metric] for query in queries]
            mean, low, high = cluster_bootstrap(values, clusters)
            entry: dict[str, Any] = {
                "mean": round(mean, 4),
                "ci95": [round(low, 4), round(high, 4)],
            }
            if arm != "text":
                deltas = [rows[arm][q.id][metric] - rows["text"][q.id][metric] for q in queries]
                delta, delta_low, delta_high = cluster_bootstrap(deltas, clusters)
                entry["minus_text"] = {
                    "mean": round(delta, 4),
                    "ci95": [round(delta_low, 4), round(delta_high, 4)],
                    "significant": delta_low > 0 or delta_high < 0,
                }
            out[arm][metric] = entry
    return out


def decide(summary: dict[str, Any]) -> dict[str, Any]:
    """The pre-registered rule, applied mechanically. See this module's docstring."""
    metric = f"ndcg@{NDCG_K}"
    pooled = summary["pooled"]["fusion"][metric]["minus_text"]
    regressions = [
        language
        for language in ("en", "ar")
        if (entry := summary["by_language"].get(language, {}).get("fusion", {}).get(metric))
        and entry["minus_text"]["significant"]
        and entry["minus_text"]["mean"] < 0
    ]
    adopt = pooled["significant"] and pooled["mean"] > 0 and not regressions
    return {
        "rule": (
            f"Adopt a visual ranking signal only if `fusion` beats `text` on {metric} over the "
            "whole corpus with a 95% document-cluster interval excluding zero, and neither "
            "language is significantly worse."
        ),
        "pooled_fusion_minus_text": pooled,
        "languages_significantly_worse": regressions,
        "outcome": "adopt" if adopt else "do_not_adopt",
    }


def restricted_to(
    documents: Sequence[Document],
    queries: Sequence[Query],
    registered: Mapping[str, Any],
) -> tuple[list[Document], list[Query]]:
    """Only the documents and queries a registered manifest named, whatever was rebuilt beside
    them: a confirmatory comparison is of the corpus it was registered on."""
    named_documents = {item["id"] for item in registered["documents"]}
    named_queries = {item["id"] for item in registered["queries"]}
    return (
        [document for document in documents if document.id in named_documents],
        [query for query in queries if query.id in named_queries],
    )


def answerable_in(queries: Sequence[Query], documents: Collection[str]) -> list[Query]:
    """The queries whose relevant pages are all in `documents`."""
    return [
        query for query in queries if all(document in documents for document, _ in query.relevant)
    ]


async def run(
    directory: Path,
    budget_usd: Decimal | None = None,
    *,
    registered: Path | None = None,
    skip_needing_ocr: bool = False,
) -> tuple[int, dict[str, Any]]:
    from config import Environment, load_settings
    from eulen.knowledge.ingestion.runtime import build_ingestion_runtime

    settings = load_settings(Environment.LOCAL)
    if (
        settings.database_url is None
        or settings.model_gateway_base_url is None
        or settings.model_gateway_api_key is None
        or settings.embedding_model is None
    ):
        return EXIT_UNRUNNABLE, {
            "error": "DATABASE_URL, MODEL_GATEWAY_BASE_URL, MODEL_GATEWAY_API_KEY and "
            "EMBEDDING_MODEL are required."
        }
    documents, queries, manifest = load_corpus(directory)
    if registered is not None:
        documents, queries = restricted_to(
            documents, queries, json.loads(registered.read_text(encoding="utf-8"))
        )

    import httpx2

    from eulen.accounts.events.activity import Activity
    from eulen.accounts.events.tinybird import build_cost_ledger_stream
    from tools.spend import DevelopmentSpend, evaluation_meter

    key = (
        settings.model_gateway_api_key.get_secret_value()
        if hasattr(settings.model_gateway_api_key, "get_secret_value")
        else str(settings.model_gateway_api_key)
    )
    async with httpx2.AsyncClient() as client:
        # §18.9 Group D, `activity = pixel_retrieval_experiment` (§32.72). Every call names
        # the embedding model it bought, so each is priced at that model's catalogued rate
        # rather than the chat model's.
        spend = DevelopmentSpend(
            build_cost_ledger_stream(settings, client),
            evaluation_meter(settings),
            activity=Activity.PIXEL_RETRIEVAL_EXPERIMENT,
            model=settings.embedding_model,
        )
        pipeline = with_cached_ocr(build_ingestion_runtime(settings, client).pipeline, directory)
        if skip_needing_ocr and not settings.ingestion_ocr_endpoint:
            pipeline._ocr = NoReadingOcr()
            pipeline._resumable = None  # the streaming path reads through the engine above
        extractions = await asyncio.to_thread(
            extract, documents, directory, pipeline, skip_needing_ocr=skip_needing_ocr
        )
        needed_ocr = sorted(document.id for document in documents if document.id not in extractions)
        documents = [document for document in documents if document.id in extractions]
        unread = {
            (document_id, page)
            for document_id, extraction in extractions.items()
            for page in extraction.ocr_pages
        }
        queries = scoreable_queries(
            answerable_in(queries, {document.id for document in documents}), unread
        )
        text_tally = Tally()
        full_text, product_text = await text_rankings(
            documents, queries, extractions, directory, settings, text_tally, spend, pipeline
        )

        async with httpx2.AsyncClient(timeout=240) as http:
            visual = VisualClient(http=http, key=key, spend=spend, budget_usd=budget_usd)
            pages_image = await page_vectors(
                documents, extractions, directory, visual, with_text=False
            )
            pages_image_text = await page_vectors(
                documents, extractions, directory, visual, with_text=True
            )
            page_calls = visual.tally.calls
            query_latencies_start = len(visual.latencies)
            query_vectors = await asyncio.gather(
                *(visual.embed(query_message(q.text)) for q in queries)
            )
            query_latencies = visual.latencies[query_latencies_start:]

    image_index = PageIndex.of(pages_image)
    image_text_index = PageIndex.of(pages_image_text)
    rankings: dict[str, dict[str, list[PageKey]]] = {arm: {} for arm in ARMS}
    for query, vector in zip(queries, query_vectors, strict=True):
        rankings["text"][query.id] = full_text[query.id]
        rankings["visual"][query.id] = image_index.rank(vector)
        rankings["visual+text"][query.id] = image_text_index.rank(vector)
        rankings["fusion"][query.id] = fuse([full_text[query.id], rankings["visual"][query.id]])
        rankings["fusion+text"][query.id] = fuse(
            [full_text[query.id], rankings["visual+text"][query.id]]
        )

    rows = {arm: {q.id: score(rankings[arm][q.id], q) for q in queries} for arm in ARMS}
    product_rows = {
        "text": {
            q.id: {"recall@product": recall_at(product_text[q.id], q.relevant, 10**6)}
            for q in queries
        },
        "visual": {
            q.id: {
                "recall@product": recall_at(
                    rankings["visual"][q.id][:PRODUCT_PASSAGES], q.relevant, PRODUCT_PASSAGES
                )
            }
            for q in queries
        },
    }

    languages = {lang: [q for q in queries if q.language == lang] for lang in ("en", "ar")}
    slices = {
        name: [q for q in queries if q.slice == name] for name in sorted({q.slice for q in queries})
    }
    summary: dict[str, Any] = {
        "pooled": summarise(rows, queries),
        "by_language": {lang: summarise(rows, members) for lang, members in languages.items()},
        "by_slice": {name: summarise(rows, members) for name, members in slices.items()},
        "by_evidence": {
            "table_or_figure": summarise(rows, [q for q in queries if q.visual_evidence]),
            "text_only": summarise(rows, [q for q in queries if not q.visual_evidence]),
        },
        "product_operating_point": summarise(product_rows, queries),
    }
    report: dict[str, Any] = {
        "item": "§33.1 item 5 — pixel-space retrieval as a ranking signal",
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "corpus": {
            "name": manifest["name"],
            "fingerprint": manifest["fingerprint"],
            "documents": len(documents),
            "documents_skipped_for_needing_ocr": needed_ocr,
            "pages_left_unread_for_want_of_ocr": len(unread),
            "pages": sum(d.pages for d in documents),
            "queries": {name: len(members) for name, members in slices.items()},
        },
        "text_arm": {
            "embedding_model": settings.embedding_model,
            "reranker": settings.retrieval_reranker_model,
            "candidate_limit": settings.retrieval_candidate_limit,
            "relevance_floor": settings.retrieval_relevance_floor,
            "chunks": sum(len(e.chunks) for e in extractions.values()),
            "ocr_pages": sum(len(e.ocr_pages) for e in extractions.values()),
        },
        "visual_arm": {
            "model": VISUAL_MODEL,
            "image_long_side": IMAGE_LONG_SIDE,
            "page_embeddings": page_calls,
            "query_latency_seconds": {
                "median": round(statistics.median(query_latencies), 3) if query_latencies else None,
                "p95": round(float(np.percentile(query_latencies, 95)), 3)
                if query_latencies
                else None,
            },
        },
        "spend": {
            "text_embedding_tokens": text_tally.tokens,
            "text_embedding_calls": text_tally.calls,
            "visual_embedding_tokens": visual.tally.tokens,
            "visual_embedding_calls": visual.tally.calls,
            "ledger": spend.report(),
            "ocr": ocr_usage(directory),
            "note": (
                "Provider-reported tokens, each priced at its embedding model's catalogued "
                "rate (eulen/accounts/pricing/catalog.toml) and recorded with "
                "`purpose = embedding`."
            ),
        },
        "summary": summary,
        "decision": decide(summary),
    }
    return EXIT_OK, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="§33.1 item 5's pixel-retrieval experiment.")
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--budget-usd", type=Decimal, default=None)
    parser.add_argument(
        "--registered", type=Path, default=None, help="A manifest naming the corpus to score."
    )
    parser.add_argument("--skip-documents-needing-ocr", action="store_true")
    arguments = parser.parse_args(argv)
    status, report = asyncio.run(
        run(
            arguments.corpus,
            arguments.budget_usd,
            registered=arguments.registered,
            skip_needing_ocr=arguments.skip_documents_needing_ocr,
        )
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    out = arguments.out or arguments.corpus / "report.json"
    out.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(
        json.dumps(report.get("decision", report), ensure_ascii=False, indent=2) + "\n"
    )
    return status


if __name__ == "__main__":
    sys.exit(main())
