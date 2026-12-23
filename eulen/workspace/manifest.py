"""The workspace block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The Library, the Writer, study cards, diagrams, exports and the reference-manager connections
(§16.1–§16.4). Its uploads are read by the knowledge block's ingestion pipeline and charged there;
what this block charges is indexing what did not arrive as an upload, and the assistant's edits.
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.metering import Action
from eulen.blocks import BlockManifest, Extension, JobQueue, QueuedJob
from eulen.workspace.cards_router import router as cards_router
from eulen.workspace.diagrams_router import router as diagrams_router
from eulen.workspace.export_router import router as export_router
from eulen.workspace.jobs import (
    import_mendeley,
    import_reference_file,
    import_zotero,
    ingest_library_item,
    render_export,
    sweep_exports,
    sweep_reference_connections,
)
from eulen.workspace.library_router import router as library_router
from eulen.workspace.reference_manager_router import router as reference_manager_router
from eulen.workspace.schedules import ensure_workspace_schedules
from eulen.workspace.writer_router import router as writer_router

MANIFEST: Final = BlockManifest(
    name="workspace",
    routes=(
        library_router,
        writer_router,
        cards_router,
        export_router,
        diagrams_router,
        reference_manager_router,
    ),
    jobs=(
        QueuedJob(ingest_library_item, JobQueue.LONG_RUNNING),
        QueuedJob(import_zotero, JobQueue.LONG_RUNNING),
        QueuedJob(import_mendeley, JobQueue.LONG_RUNNING),
        QueuedJob(import_reference_file, JobQueue.LONG_RUNNING),
        QueuedJob(render_export, JobQueue.LONG_RUNNING),
        QueuedJob(sweep_exports, JobQueue.SCHEDULED),
        QueuedJob(sweep_reference_connections, JobQueue.SCHEDULED),
    ),
    # The export recovery sweep, due in one interval: a fresh deployment has nothing to recover.
    schedules=(ensure_workspace_schedules,),
    settings=frozenset(
        {
            "diagram_render_rate_limit_per_hour",
            "document_content_max_bytes",
            "export_rate_limit_per_hour",
            "library_upload_rate_limit_per_hour",
            "mendeley_client_id",
            "mendeley_client_secret",
            "mendeley_redirect_uri",
            "oauth_token_encryption_keys",
            "reference_import_rate_limit_per_hour",
            "reference_manager_import_max_entries",
            "zotero_client_id",
            "zotero_client_secret",
            "zotero_redirect_uri",
        }
    ),
    # D7: declared, and not yet in `[tool.eulen.model_experience].paths`, which waits for D9's
    # one calibration run at the end of Phase 1 so the hold record is measured once.
    prompts=(
        "eulen/workspace/card_generation.py",
        "eulen/workspace/conversation_review.py",
        "eulen/workspace/drafting.py",
        "eulen/workspace/feedback.py",
        "eulen/workspace/writer_sources.py",
    ),
    actions=frozenset({Action.LIBRARY_INDEXING, Action.WRITER_DRAFT}),
    # Imported: attachments and the agent query interface, the ingestion pipeline and the
    # Library's corpus. Dispatched by name: a card review counted towards the streak.
    needs=frozenset({"chat", "knowledge", "retention"}),
    # §3.3's reference managers. Each degrades (D5 (b)): a vendor without its application or
    # an encryption key is not offered, and a student's token is never stored in the clear.
    extensions=(
        Extension(name="reference.zotero", point="reference managers"),
        Extension(name="reference.mendeley", point="reference managers"),
    ),
)
