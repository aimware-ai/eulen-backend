"""The retrieval and knowledge block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The book library, the academic source stack, external fetch and web search, citation grounding and
the ingestion pipeline both upload doors share (§10). It owns more extension points than any other
block — retrieval sources, academic providers, web-search providers, fetch rungs, the reranker,
document parsers and OCR engines (§3.3) — and every vendor the product bills by the unit.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.metering import Action
from eulen.accounts.pricing.vendors import Vendor
from eulen.blocks import BlockManifest, Extension, JobQueue, QueuedJob, Unavailable
from eulen.knowledge.external.jobs import ensure_knowledge_schedules, refresh_retractions
from eulen.knowledge.ingestion.jobs import ingest_attachment
from eulen.knowledge.jobs import (
    ensure_corpus_schedules,
    read_stated_dois,
    sweep_stalled_ingestions,
    sweep_superseded_chunks,
)

MANIFEST: Final = BlockManifest(
    name="knowledge",
    jobs=(
        QueuedJob(ingest_attachment, JobQueue.LONG_RUNNING),
        QueuedJob(refresh_retractions, JobQueue.SCHEDULED),
        QueuedJob(sweep_superseded_chunks, JobQueue.SCHEDULED),
        QueuedJob(sweep_stalled_ingestions, JobQueue.SCHEDULED),
        QueuedJob(read_stated_dois, JobQueue.SCHEDULED),
    ),
    schedules=(
        # §32.40's retraction sweep, due immediately: until it first runs, `source_records` holds
        # no retractions and the exclusion excludes nothing, so a fresh deployment that waited a
        # day would spend that day able to ground answers in withdrawn papers.
        ensure_knowledge_schedules,
        # The superseded-chunk retention sweep, due in a day, and the stalled-ingestion sweep, due
        # in ten minutes: a fresh deployment has nothing superseded and nothing stalled, and
        # nothing is wrong while they have not run. With them, the DOIs of files stored without
        # them, due in an hour.
        ensure_corpus_schedules,
    ),
    settings=frozenset(
        {
            "arabic_verification_ratio",
            "browser_cdp_url",
            "core_api_key",
            "corpus_retention_days",
            "corpus_retention_sweep_hours",
            "corpus_retention_sweep_limit",
            "crossref_contact_email",
            "disabled_retrieval_providers",
            "fetch_host_penalty_seconds",
            "fetch_host_requests_per_minute",
            "fetch_max_bytes",
            "fetch_pdf_max_bytes",
            "fetch_read_deadline_seconds",
            "fetch_read_processes",
            "fetch_timeout_seconds",
            "firecrawl_api_key",
            "firecrawl_pdf_max_pages",
            "grobid_url",
            "ingestion_manifest_key",
            "ingestion_ocr_api_key",
            "ingestion_ocr_concurrency",
            "ingestion_ocr_endpoint",
            "ingestion_ocr_engine",
            "ingestion_ocr_handwriting_accepted",
            "openalex_api_key",
            "openalex_daily_search_calls",
            "pubmed_api_key",
            "retraction_refresh_hours",
            "retrieval_candidate_limit",
            "retrieval_descent_timeout_seconds",
            "retrieval_enrichment_grace_seconds",
            "retrieval_enrichment_providers",
            "retrieval_relevance_floor",
            "retrieval_rerank_candidates",
            "retrieval_rerank_candidates_arabic",
            "retrieval_reranker_hedge_seconds",
            "retrieval_reranker_max_retries",
            "retrieval_reranker_timeout_seconds",
            "retrieval_reranker_type",
            "retrieval_rung_ceiling",
            "router_cache_seconds",
            "semantic_scholar_api_key",
            "springer_nature_api_key",
            "visual_embedding_image_long_side",
            "visual_embedding_ingest_concurrency",
            "visual_embedding_jpeg_quality",
            "visual_embedding_max_retries",
            "visual_embedding_page_text_characters",
            "visual_embedding_query_timeout_seconds",
            "visual_embedding_request_timeout_seconds",
            "web_cache_ttl_hours",
            "web_search_api_key",
        }
    ),
    prompts=(
        "eulen/knowledge/citations.py",
        "eulen/knowledge/external/boundary.py",
        "eulen/knowledge/ingestion/chunking.py",
        "eulen/knowledge/ingestion/source.py",
        "eulen/knowledge/ingestion/structural.py",
        "eulen/knowledge/passages.py",
        "eulen/knowledge/routing.py",
    ),
    # A file's reading is charged the same way through both doors it arrives by — a
    # chat attachment and a Library upload (`knowledge/ingestion/metering.py`).
    actions=frozenset({Action.ATTACHMENT_PROCESSING, Action.WEB_SEARCH_CALL}),
    vendors=frozenset(
        {
            Vendor.AZURE_DOCUMENT_INTELLIGENCE,
            Vendor.BRAVE,
            Vendor.FIRECRAWL,
            Vendor.HOSTED_BROWSER,
            Vendor.OPENALEX,
            Vendor.TAVILY,
        }
    ),
    # Handed in: chat's attachment ingestor and store, and workspace's Library store, which the
    # ingestion jobs and the stalled-ingestion sweep work through.
    needs=frozenset({"chat", "workspace"}),
    # §3.3's retrieval and document extension points. Every one degrades (D5 (b)): a provider,
    # rung or stage that cannot run is skipped and recorded (§32.44, §32.71), a route that cannot
    # be served is not offered. OCR alone refuses, because production without it accepts a
    # scanned PDF and refuses it only once a student is waiting (`config/production.py`).
    extensions=(
        Extension(name="academic.openalex", point="AcademicProvider"),
        Extension(name="academic.doaj", point="AcademicProvider"),
        Extension(name="academic.crossref", point="AcademicProvider"),
        Extension(name="academic.pubmed", point="AcademicProvider"),
        Extension(name="academic.arxiv", point="AcademicProvider"),
        Extension(name="academic.springer", point="AcademicProvider"),
        Extension(name="academic.core", point="AcademicProvider"),
        Extension(name="academic.semanticscholar", point="AcademicProvider"),
        Extension(name="websearch", point="WebSearch"),
        Extension(name="fetch.firecrawl", point="FetchLadder"),
        Extension(name="fetch.browser", point="FetchLadder"),
        Extension(name="reranker", point="Reranker"),
        Extension(name="ocr", point="OcrEngine", unavailable=Unavailable.REFUSES),
        Extension(name="parser.structural", point="DocumentParser"),
        Extension(name="parser.transcription", point="DocumentParser"),
        Extension(name="parser.grobid", point="DocumentParser"),
    ),
)
