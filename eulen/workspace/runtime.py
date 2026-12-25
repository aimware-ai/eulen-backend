"""The per-process workspace collaborators, assembled once (§16.1–§16.4).

Built in the application's lifespan and read off `app.state`, for the same reason every
other runtime is: the Library upload path holds a database, object storage and an
ingestion pipeline, and rebuilding any of them per request would reopen a connection pool
or reload a parser on the busiest routes in the product.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import httpx2
from arq import ArqRedis
from fastapi import Request

from config.base import AppSettings
from eulen.accounts.credits import CreditService
from eulen.data.engine import Database
from eulen.data.objects import ObjectStorage
from eulen.data.redis import Cache, Claims, RedisConnection
from eulen.inference.metered import MeteredInference
from eulen.inference.runtime import InferenceRuntime
from eulen.knowledge.corpus import EmbedManyFn, build_embedder
from eulen.knowledge.external.preprint_resolution import PreprintResolver
from eulen.knowledge.external.works import WorkFinder
from eulen.knowledge.ingestion.metering import UploadMetering
from eulen.knowledge.ingestion.runtime import IngestionRuntime
from eulen.knowledge.runtime import KnowledgeRuntime
from eulen.security.secretbox import SecretBox, SecretBoxError, parse_keys
from eulen.services.diagrams import PictureRenderer
from eulen.workspace.indexing import LibraryIndexer
from eulen.workspace.ingestion import LibraryIngestor

STATE_ATTRIBUTE: Final = "workspace"
"""Where the runtime lives on `app.state`."""


@dataclass(frozen=True, slots=True)
class WorkspaceRuntime:
    """Everything a Library, Writer, cards or export route needs, built once per
    process."""

    database: Database
    storage: ObjectStorage
    ingestor: LibraryIngestor
    indexer: LibraryIndexer
    """Embeds a pinned passage and charges the student for it (`eulen.workspace.indexing`)."""

    metered: MeteredInference
    """§18's metering and §20's admission, over the process's one provider client.

    What §16.2's assistant drafting and §16.3's card generation need: both make exactly one
    model call on a student's behalf, and both go through the same credit service and the same
    admission semaphore every other provider call does (§0.3 — nothing reaches a provider
    except through it). Shared rather than built here, so a draft contends for provider
    capacity with the chat turns and Deep Research runs it is competing against."""

    oauth_state: Cache
    """Short-lived storage for a pending OAuth1 request token between Zotero's
    authorize redirect and its callback (§16.1) — the one piece of state a stateless
    request/callback pair needs, and the same `Cache` role every other short-lived value
    in this backend uses (§4.4)."""

    http: httpx2.AsyncClient
    """The process's shared outbound client, for the three OAuth token calls the
    reference-manager connect routes make (§21.4). The same client every other runtime holds,
    not a fresh connection pool built per connect request."""

    claims: Claims
    """The leases that make a retryable model call happen once (§16.3, §18.5).

    A second `Cache` wrapper over the same connection, deliberately rather than reusing
    `oauth_state`: that field is named for the one thing it holds, a pending OAuth1 request
    token, and a claim is a different kind of short-lived value with a different rule — a lease
    nobody may read, only hold. Both are stateless wrappers over one pool, so the second costs
    nothing but a name that tells the truth."""

    pictures: PictureRenderer
    """What draws the pictures `POST /v1/diagrams/preview` answers with (§16.4.1): the
    process's one connection to the diagram browser, built and closed by the composition root,
    which hands it the browser and timeout the platform tier's settings name."""

    knowledge: KnowledgeRuntime
    """Retrieval, for a Writer draft written from sources the student names
    (`writer_sources`)."""

    embed: EmbedManyFn | None
    """What such a draft's query is embedded with, or `None` where nothing can."""

    works: WorkFinder
    """What a DOI or a web address a student gives is, for a reference they add (§16.1)."""

    preprints: PreprintResolver
    """What the registrants say a reference's work is (§22.4), asked for one the student adds as
    the import job asks it for theirs."""

    english_configuration: str
    arabic_configuration: str
    """The text search configurations a reference's passage is lexed under."""

    queue: ArqRedis | None = None
    """Where Library ingestion, reference-manager import and export-render jobs are
    dispatched, or `None` where no broker is configured (§24.2)."""

    queue_of: Callable[[str], str] | None = None
    """Which queue a job is registered on — `eulen.worker.queue_of`, injected for the reason
    `ChatRuntime.queue_of` gives: the worker registers this package's jobs, so importing its
    registry here would be a cycle (`EULEN_MODULAR_MONOLITH.md` §4.3, B1)."""

    secrets: SecretBox | None = None
    """What a student's Zotero and Mendeley tokens are encrypted with. `None` means the vendors
    are unavailable — a connection is refused, never stored in the clear (§32.44)."""

    zotero_client_id: str | None = None
    zotero_client_secret: str | None = None
    zotero_redirect_uri: str | None = None
    mendeley_client_id: str | None = None
    mendeley_client_secret: str | None = None
    mendeley_redirect_uri: str | None = None
    client_origin: str | None = None
    """The app's public origin, where a reference manager's callback sends the student back to
    (`reference_manager_router`); `None` answers the callback in JSON instead."""
    reference_manager_import_max_entries: int = 2_000
    diagram_max_characters: int = 20_000
    document_content_max_bytes: int = 2_000_000

    @property
    def zotero_offered(self) -> bool:
        """Zotero is offered only where its application is configured **and** there is a key to
        encrypt the student's token with: a connection is refused rather than stored in the
        clear."""
        return (
            self.secrets is not None
            and self.zotero_client_id is not None
            and self.zotero_client_secret is not None
            and self.zotero_redirect_uri is not None
        )

    @property
    def mendeley_offered(self) -> bool:
        """Mendeley, on the same rule as `zotero_offered`."""
        return (
            self.secrets is not None
            and self.mendeley_client_id is not None
            and self.mendeley_client_secret is not None
            and self.mendeley_redirect_uri is not None
        )

    def extension_states(self) -> dict[str, bool]:
        """The reference-manager vendors this process offers, for a role's startup line
        (`EULEN_MODULAR_MONOLITH.md` §5.3) — the rule the connect routes apply."""
        return {
            "reference.zotero": self.zotero_offered,
            "reference.mendeley": self.mendeley_offered,
        }


def runtime_of(request: Request) -> WorkspaceRuntime:
    runtime = getattr(request.app.state, STATE_ATTRIBUTE, None)
    if not isinstance(runtime, WorkspaceRuntime):  # pragma: no cover — wiring defect
        raise RuntimeError(
            "The workspace runtime is not registered on this application; "
            "`create_app` builds it in the lifespan."
        )
    return runtime


def build_secret_box(settings: AppSettings) -> SecretBox | None:
    """The box the reference-manager tokens are sealed with, or `None` where none is configured.

    A malformed key is a boot failure, not a silent `None`: a deployment that meant to encrypt
    and mistyped the key must not come up offering connections it cannot protect.
    """
    spec = settings.oauth_token_encryption_keys
    if spec is None:
        return None
    try:
        return parse_keys(spec.get_secret_value())
    except SecretBoxError as error:
        raise RuntimeError(f"OAUTH_TOKEN_ENCRYPTION_KEYS is malformed: {error}") from error


def build_workspace_runtime(
    settings: AppSettings,
    database: Database,
    storage: ObjectStorage,
    inference: InferenceRuntime,
    ingestion: IngestionRuntime,
    redis: RedisConnection,
    queue: ArqRedis | None,
    queue_of: Callable[[str], str] | None,
    metering: CreditService,
    http: httpx2.AsyncClient,
    pictures: PictureRenderer,
    knowledge: KnowledgeRuntime,
) -> WorkspaceRuntime:
    """Assemble §16's workspace layer.

    Shares `inference.gateway` and `ingestion.pipeline`/`ingestion.grobid` with
    the request path rather than building second copies of either — the same reasoning
    `chat/runtime.py`'s `build_chat_runtime` gives for sharing one embedder and one
    generation stream.
    """
    embed: EmbedManyFn | None = build_embedder(inference.gateway, settings.embedding_model)
    ingestor = LibraryIngestor(
        database=database,
        storage=storage,
        pipeline=ingestion.pipeline,
        grobid=ingestion.grobid,
        metering=UploadMetering(
            credits=metering,
            database=database,
            ocr_engine=ingestion.pipeline.ocr_engine_name,
            transcription_model=settings.transcription_model,
        ),
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        embedding_model=settings.embedding_model,
        embed=embed,
    )
    return WorkspaceRuntime(
        secrets=build_secret_box(settings),
        database=database,
        storage=storage,
        ingestor=ingestor,
        metered=inference.metered,
        indexer=LibraryIndexer(
            credits=metering,
            database=database,
            embedding_model=settings.embedding_model,
            embed=embed,
        ),
        oauth_state=Cache(redis),
        http=http,
        claims=Claims(redis),
        pictures=pictures,
        knowledge=knowledge,
        embed=embed,
        works=knowledge.works,
        preprints=knowledge.preprints,
        english_configuration=settings.retrieval_text_search_config_en,
        arabic_configuration=settings.retrieval_text_search_config_ar,
        queue=queue,
        queue_of=queue_of,
        zotero_client_id=settings.zotero_client_id,
        zotero_client_secret=settings.zotero_client_secret,
        zotero_redirect_uri=settings.zotero_redirect_uri,
        mendeley_client_id=settings.mendeley_client_id,
        mendeley_client_secret=settings.mendeley_client_secret,
        mendeley_redirect_uri=settings.mendeley_redirect_uri,
        client_origin=settings.client_origin,
        reference_manager_import_max_entries=settings.reference_manager_import_max_entries,
        diagram_max_characters=settings.diagram_max_characters,
        document_content_max_bytes=settings.document_content_max_bytes,
    )


__all__ = [
    "STATE_ATTRIBUTE",
    "WorkspaceRuntime",
    "build_secret_box",
    "build_workspace_runtime",
    "runtime_of",
]
