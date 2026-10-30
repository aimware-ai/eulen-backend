"""The conversation block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

Threads, turns, attachments and streaming (§7), and the work a turn causes after it answers — the
memory judge, the fact's embedding and the title — which run as this block's jobs because a turn is
what causes them (§11.3).
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.metering import Action
from eulen.blocks import BlockManifest, JobQueue, QueuedJob
from eulen.chat.attachment_router import router as attachment_router
from eulen.chat.conductor import ensure_chat_schedules
from eulen.chat.jobs import (
    embed_memory,
    extract_memory,
    generate_title,
    run_turn,
    sweep_stalled_turns,
)
from eulen.chat.router import router as chat_router

MANIFEST: Final = BlockManifest(
    name="chat",
    routes=(chat_router, attachment_router),
    jobs=(
        QueuedJob(run_turn, JobQueue.INTERACTIVE),
        QueuedJob(extract_memory, JobQueue.POST_TURN),
        QueuedJob(embed_memory, JobQueue.POST_TURN),
        QueuedJob(generate_title, JobQueue.POST_TURN),
        QueuedJob(sweep_stalled_turns, JobQueue.SCHEDULED),
    ),
    # §7.9's stalled-turn sweep, due immediately: a restart after an incident repairs the threads
    # the incident left stuck before anyone has to notice them.
    schedules=(ensure_chat_schedules,),
    settings=frozenset(
        {
            "attachment_ready_wait_seconds",
            "deep_research_suggest_threshold",
            "skill_catalog_max_entries",
            "turn_heartbeat_seconds",
            "turn_pickup_grace_seconds",
            "turn_queue_max_pending_per_author",
            "turn_queue_max_pending_per_thread",
            "turn_stall_seconds",
        }
    ),
    prompts=(
        "eulen/chat/attachment_context.py",
        "eulen/chat/compaction.py",
        "eulen/chat/titles.py",
    ),
    actions=frozenset(
        {
            Action.LOW_REASONING_MESSAGE,
            Action.MEDIUM_REASONING_MESSAGE,
            Action.HIGH_REASONING_MESSAGE,
        }
    ),
    # Imported: retrieval and ingestion, and the memory a turn reads and writes. Filled by the
    # composition roots: the agent query interface and an attached paper's references. Dispatched
    # by name: an attachment's ingestion, and the activity a streak counts.
    needs=frozenset({"agent", "knowledge", "memory", "retention", "workspace"}),
)
