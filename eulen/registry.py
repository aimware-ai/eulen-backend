"""The block registry: every manifest the process roles serve, by explicit import
(`EULEN_MODULAR_MONOLITH.md` §5.2).

`eulen/main.py` mounts `MANIFESTS`' routes, `eulen/scheduler.py` runs their seeders and
`eulen/worker.py` holds its queue registry to their jobs, and each first runs the startup check
(`eulen.blocks.require_available`). A block that is not imported here does not exist in any
process; adding one is a line here and a manifest in its own package, and `lint-imports` gives the
new package its place in the layers before anything can mount it.

**Order is mount order.** The kernel comes first, so `/health` and the session, capabilities and
institution routes mount ahead of every block, then the blocks in the order the API has always
mounted them: published routes in this order, then internal ones in this order
(`eulen.blocks.mounted_routes`). It decides nothing else — each seeder inserts only its own rows and
the worker keys jobs by name.

**The kernel's manifest lives here rather than in a kernel package**, because the manifest type
sits above the kernel it describes: it names the kernel's tool declarations and metered actions, so
a kernel package importing it would import upward (`[tool.importlinter]`'s `layers`).
"""

from __future__ import annotations

from typing import Final

from eulen.accounts.capabilities import router as capabilities_router
from eulen.accounts.catalogue_router import router as catalogue_router
from eulen.accounts.exams_router import router as exams_router
from eulen.accounts.institution_admin import router as institution_router
from eulen.accounts.jobs import (
    ensure_accounts_schedules,
    sweep_expired_grants,
    sweep_holds,
    watch_identity_provider,
)
from eulen.accounts.router import router as session_router
from eulen.accounts.send_email_hook import ACCOUNT_EMAIL_EXTENSION
from eulen.accounts.send_email_hook import router as account_email_router
from eulen.accounts.standing_admin import router as account_standing_router
from eulen.agent.manifest import MANIFEST as AGENT
from eulen.analytics.manifest import MANIFEST as ANALYTICS
from eulen.billing.manifest import MANIFEST as BILLING
from eulen.blocks import BlockKind, BlockManifest, Extension, JobQueue, QueuedJob, Unavailable
from eulen.chat.manifest import MANIFEST as CHAT
from eulen.kit.manifest import MANIFEST as KIT
from eulen.knowledge.manifest import MANIFEST as KNOWLEDGE
from eulen.memory.manifest import MANIFEST as MEMORY
from eulen.observability.router import router as health_router
from eulen.retention.manifest import MANIFEST as RETENTION
from eulen.security.jobs import ensure_system_schedules, refresh_disposable_domains
from eulen.services.manifest import MANIFEST as SERVICES
from eulen.workspace.manifest import MANIFEST as WORKSPACE

KERNEL: Final = BlockManifest(
    name="kernel",
    kind=BlockKind.KERNEL,
    # The health probes sit outside `/v1` because they are the platform's, not the product's
    # (§25.5); the session, capabilities and institution routes are the authorization boundary's,
    # and the catalogue's reads are what the profile is picked from.
    routes=(
        health_router,
        session_router,
        capabilities_router,
        institution_router,
        catalogue_router,
        exams_router,
    ),
    # The identity provider's send-email hook (§32.115): its caller is the identity provider,
    # authenticated by a Standard Webhooks signature rather than a bearer token, so it is a machine
    # route outside `/v1` and the schema, like billing's Stripe webhook.
    # The operators' suspend, close and reopen (§5.8) come with it, on the signed admin surface.
    internal_routes=(account_email_router, account_standing_router),
    jobs=(
        QueuedJob(refresh_disposable_domains, JobQueue.SCHEDULED),
        QueuedJob(sweep_holds, JobQueue.SCHEDULED),
        QueuedJob(watch_identity_provider, JobQueue.SCHEDULED),
        QueuedJob(sweep_expired_grants, JobQueue.SCHEDULED),
    ),
    schedules=(
        # §5.1's disposable-domain refresh, due immediately, so a fresh deployment's first signup
        # already meets a blocklist.
        ensure_system_schedules,
        # §18.5's metering sweep, due immediately: it releases the actions a dead process
        # stranded and lands the movements still owed, so a restart after an incident leaves
        # nothing counted as running that is not. The identity-provider watch is seeded beside it,
        # due immediately too, so a deploy that broke the provider's keys is seen on the first poll,
        # and so is §19.7's sweep of the granted plans whose date has passed.
        ensure_accounts_schedules,
    ),
    prompts=(
        "eulen/inference/audience.py",
        "eulen/inference/caller.py",
        "eulen/inference/campus.py",
        "eulen/inference/context.py",
        "eulen/inference/guide.py",
        "eulen/inference/prompt.py",
        "eulen/inference/structured.py",
        "eulen/inference/tools.py",
        "eulen/inference/wire.py",
    ),
    # Handed in: billing's plan catalogue, which the capabilities endpoint reads plans from,
    # and the account departures agent, workspace and retention register for their study groups,
    # reference-manager connections and announcement dismissals. So no deployment can disable any
    # of the four.
    needs=frozenset({"agent", "billing", "retention", "workspace"}),
    # §33.1 item 5's visual ranking signal, built inside retrieval's runtime. It degrades (D5
    # (b)): an unconfigured model leaves the hybrid ranking unwrapped (§32.44).
    extensions=(
        Extension(name="embedding.visual", point="VisualEmbedder"),
        # The account emails (§32.115) — every sign-up confirmation and password reset. D5 (a):
        # they have no second channel, so a production `api` that cannot send them refuses to
        # start rather than serving sign-ups nobody can confirm (founder decision D20).
        Extension(
            name=ACCOUNT_EMAIL_EXTENSION, point="AccountMailer", unavailable=Unavailable.REFUSES
        ),
    ),
)
"""Context assembly and the one metered provider path, metering, identity and entitlement, and the
platform beneath them (§3.1). Fixed: it cannot be disabled, and it owns every setting no block
claims."""

MANIFESTS: Final[tuple[BlockManifest, ...]] = (
    KERNEL,
    # The platform-services tier (§3.4), in the layers contract's order: after the kernel it is
    # built from, before the blocks that reach it. It serves nothing of its own — no route, job or
    # seeder — and is here so the startup check covers the services every block may call.
    SERVICES,
    CHAT,
    MEMORY,
    BILLING,
    AGENT,
    WORKSPACE,
    RETENTION,
    ANALYTICS,
    KNOWLEDGE,
    KIT,
)
"""Every manifest, in mount order: the kernel, the platform-services tier, then the blocks."""
