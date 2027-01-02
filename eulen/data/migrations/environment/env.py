"""Alembic's entry point, wired for async SQLAlchemy and for this backend's logging.

Three departures from Alembic's stock template, each deliberate:

1. **No `logging.config.fileConfig` call.** The template's first act is to reconfigure
   the root logger from `alembic.ini`, which would replace the structured, redacted
   handler this process installs (§25.1) with a plain one. A migration that logs a
   connection string through an unredacted handler is exactly the failure redaction
   exists to prevent, and it would happen in the one context where the connection string
   is definitely in scope.

2. **The URL comes from `config/`, not from `alembic.ini`.** One configuration surface
   (§32.66), and no credential in source control.

3. **A caller may supply its own connection** through `config.attributes["connection"]`.
   That is what lets the test suite run the migration set inside a transaction against a
   database it created for the purpose, rather than shelling out and hoping the
   environment agrees.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from alembic import context
from alembic.runtime.environment import NameFilterParentNames, NameFilterType
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from config import get_settings
from eulen.accounts.events.memory_outbox import PendingMemoryEvent
from eulen.accounts.events.outbox import OutboundEvent
from eulen.accounts.institutions import (
    Institution,
    InstitutionEvent,
    InstitutionExport,
    InstitutionSeat,
)
from eulen.accounts.metering import (
    BalanceMovement,
    CallExposure,
    CreditBucket,
    CreditLedgerEntry,
    LedgerLine,
    OverageBalance,
    WebSearchQuota,
)
from eulen.accounts.models import (
    AccountAction,
    CatalogueImport,
    Consent,
    Course,
    Exam,
    Major,
    PictureModeration,
    ProfilePicture,
    Programme,
    ProgrammeCourse,
    University,
    User,
    UserIdentity,
)
from eulen.accounts.subscriptions import EntitlementSnapshot, PlanGrant, Subscription
from eulen.agent.models import (
    CouncilSession,
    CouncilTake,
    CouncilTrailItem,
    DeepResearchRun,
    DeepResearchTrailItem,
    ScheduledTask,
    StudyGroup,
    StudyGroupCardSet,
    StudyGroupEvent,
    StudyGroupInvite,
    StudyGroupMember,
    StudyGroupReport,
    TaskRun,
)
from eulen.analytics.models import AccountErasure, AccountExport
from eulen.billing.models import (
    OveragePurchase,
    PlanRenewalStop,
    SeatFallbackCharge,
    SeatFallbackConsent,
    StripeEvent,
)
from eulen.chat.attachments import Attachment, MessageAttachment
from eulen.chat.models import (
    AnswerFeedback,
    Generation,
    Message,
    MessageCitation,
    Thread,
    TurnRequest,
    WorkRecordRow,
)
from eulen.data.base import Base
from eulen.data.engine import DatabaseNotConfiguredError, normalise_database_url
from eulen.data.scheduling import DueWork
from eulen.knowledge.external.models import SourceRecord, WebCacheEntry
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusDocumentPage,
    CorpusDocumentReferences,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    CorpusPageEmbedding,
    CorpusPageImage,
    OcrPageResult,
    RetrievalEvent,
)
from eulen.memory.models import UserMemory
from eulen.retention.models import (
    AccountNotice,
    AccountNoticeDelivery,
    Announcement,
    AnnouncementDismissal,
)
from eulen.security.abuse import DeviceSignal
from eulen.security.email_domains import DisposableDomain
from eulen.services.models import (
    DailyActivity,
    Notification,
    NotificationPreference,
    Recap,
)
from eulen.workspace.models import (
    Card,
    CardAttempt,
    CardSchedule,
    CardSet,
    CardSetAttempt,
    Document,
    DocumentCitation,
    DocumentEditRequest,
    DocumentFeedback,
    DocumentRevision,
    Export,
    LibraryItem,
    PageRead,
    ReadingPosition,
    ReferenceFileImport,
    ReferenceImportRecord,
    ReferenceManagerConnection,
)

MAPPED_MODELS = (
    AccountAction,
    AccountNotice,
    AccountNoticeDelivery,
    AccountErasure,
    AccountExport,
    Announcement,
    AnnouncementDismissal,
    AnswerFeedback,
    Attachment,
    BalanceMovement,
    CallExposure,
    Card,
    CardAttempt,
    CardSchedule,
    CardSet,
    CardSetAttempt,
    CatalogueImport,
    Consent,
    CorpusChunk,
    CorpusChunkEmbedding,
    CorpusDocument,
    CorpusDocumentPage,
    CorpusDocumentReferences,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    CorpusPageEmbedding,
    CorpusPageImage,
    CouncilSession,
    CouncilTake,
    CouncilTrailItem,
    CreditBucket,
    CreditLedgerEntry,
    DailyActivity,
    DeepResearchRun,
    DeepResearchTrailItem,
    DeviceSignal,
    DisposableDomain,
    Document,
    DocumentCitation,
    DocumentEditRequest,
    DocumentFeedback,
    DocumentRevision,
    DueWork,
    EntitlementSnapshot,
    Exam,
    Export,
    Generation,
    Institution,
    InstitutionEvent,
    InstitutionExport,
    InstitutionSeat,
    LedgerLine,
    LibraryItem,
    Major,
    Message,
    MessageAttachment,
    MessageCitation,
    Notification,
    NotificationPreference,
    OcrPageResult,
    OutboundEvent,
    OverageBalance,
    OveragePurchase,
    PendingMemoryEvent,
    PlanGrant,
    PlanRenewalStop,
    ProfilePicture,
    PictureModeration,
    PageRead,
    ReadingPosition,
    Recap,
    ReferenceFileImport,
    ReferenceImportRecord,
    ReferenceManagerConnection,
    RetrievalEvent,
    ScheduledTask,
    SeatFallbackCharge,
    SeatFallbackConsent,
    SourceRecord,
    StripeEvent,
    StudyGroup,
    StudyGroupCardSet,
    StudyGroupEvent,
    StudyGroupInvite,
    StudyGroupMember,
    StudyGroupReport,
    Subscription,
    TaskRun,
    Thread,
    TurnRequest,
    Course,
    Programme,
    ProgrammeCourse,
    University,
    User,
    UserIdentity,
    UserMemory,
    WebCacheEntry,
    WebSearchQuota,
    WorkRecordRow,
)
"""Every mapped model, listed so importing this module registers all of their tables.

Autogenerate reads `Base.metadata`, which only knows about model modules something has
imported — so a model whose module is missing here is a table Alembic confidently
proposes **dropping**. Naming the classes in a tuple rather than importing them for
their side effect keeps that list something a reader and a linter both see, and
`tests/eulen/data/test_migrations.py` asserts it covers every mapped table, so the next
phase's tables cannot be forgotten quietly.
"""

AWAITING_MODEL: Final = frozenset(
    {
        ("table", None, "kit_keys"),
        ("table", None, "kit_requests"),
        ("column", "threads", "kit_key_id"),
        ("column", "threads", "kit_knows_me"),
        ("index", "threads", "ix_threads_kit_key_id"),
        ("foreign_key_constraint", "threads", "fk_threads_kit_key_id_kit_keys"),
        ("column", "turn_requests", "instructions"),
        ("column", "turn_requests", "reasoning_level"),
        ("column", "attachments", "kit_key_id"),
        ("index", "attachments", "uq_attachments_kit_key_id_sha256"),
        ("foreign_key_constraint", "attachments", "fk_attachments_kit_key_id_kit_keys"),
    }
)
"""What the database has and no model maps yet, by kind, table and name, for the one release §30.4
puts between the migration that adds it and the code that maps it (0121, §16.7).

The comparison below would otherwise report each as something to drop. The set goes in the release
whose code maps them."""

config = context.config

target_metadata = Base.metadata


def _configuration() -> dict[str, Any]:
    """The engine configuration, built from the settings surface."""
    settings = get_settings()
    if settings.database_url is None:
        raise DatabaseNotConfiguredError
    url, connect_args = normalise_database_url(settings.database_url)
    return {"sqlalchemy.url": url, "sqlalchemy.connect_args": connect_args}


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of executing it (`alembic upgrade --sql`).

    Useful for review of a migration against a production schema before it runs, which
    is the point at which expand-migrate-contract (§30.4) is easiest to check.
    """
    context.configure(
        url=_configuration()["sqlalchemy.url"],
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_name=_is_compared,
    )
    with context.begin_transaction():
        context.run_migrations()


def _is_compared(
    name: str | None, type_: NameFilterType, parent_names: NameFilterParentNames
) -> bool:
    """Whether a name found in the database takes part in the comparison with the models."""
    return (type_, parent_names.get("table_name"), name) not in AWAITING_MODEL


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_name=_is_compared,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    engine = async_engine_from_config(_configuration(), prefix="sqlalchemy.")
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
            await connection.commit()
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    """Run migrations against a real connection."""
    supplied = config.attributes.get("connection")
    if supplied is not None:
        _run(supplied)
        return
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
