"""The retention block's manifest (`EULEN_MODULAR_MONOLITH.md` §5).

The Dashboard, the streak and the weekly recap (§17), and the announcements an account is shown
until it closes them (D28), with their operations on the administrative surface. Notification
delivery, its row and the mailer are the platform tier's (`eulen.services`, B4): four blocks raise
notifications, so no one of them owns the deliverer. The recap is the one call here that puts text
in front of the model, and its cost is the platform's rather than a student's (§18.9 Group A), so
this block holds no metered action.
"""

from __future__ import annotations

from typing import Final

from eulen.blocks import BlockManifest, JobQueue, QueuedJob
from eulen.retention.admin import router as admin_router
from eulen.retention.jobs import (
    ensure_retention_schedules,
    generate_weekly_recaps,
    record_activity,
    record_card_review,
    record_reading,
    send_study_reminders,
)
from eulen.retention.router import router as retention_router

MANIFEST: Final = BlockManifest(
    name="retention",
    routes=(retention_router,),
    # The announcement operations of the machine-only administrative surface (D28).
    internal_routes=(admin_router,),
    jobs=(
        QueuedJob(record_activity, JobQueue.POST_TURN),
        QueuedJob(record_card_review, JobQueue.POST_TURN),
        QueuedJob(record_reading, JobQueue.POST_TURN),
        QueuedJob(generate_weekly_recaps, JobQueue.SCHEDULED),
        QueuedJob(send_study_reminders, JobQueue.SCHEDULED),
    ),
    # §17.3's weekly recap sweep, due at the coming Monday rather than immediately: a fresh
    # deployment has no week of history to summarise. And the study-reminder sweep, every five
    # minutes.
    schedules=(ensure_retention_schedules,),
    prompts=("eulen/retention/recap.py",),
    # Imported: the conversation models the streak counts, and the agent query interface the
    # Dashboard and the recap read tasks through. Handed in: workspace's counts of cards due,
    # which the Dashboard and the study reminder show, and of cards reviewed and pages read, which
    # the streak counts (D3).
    needs=frozenset({"chat", "workspace"}),
)
