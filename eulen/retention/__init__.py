"""Retention surfaces.

§1 area 8 — §17. Established in Phase 12.

Dashboard, streak, the weekly recap, notifications, and announcements (D28).

Status is earned and real or it is not shown (`CLAUDE.md` §5.4): a streak is computed
from actual usage and never inflated, and a recap reflects only what the student
actually did. Dormancy is computed from current entitlement at use time, never
materialised by a destructive write (§32.58), so a downgrade pauses rather than deletes
and a re-upgrade resumes exactly.

The rows behind the first four — `notifications`, `notification_preferences`, `daily_activity`
and `recaps` (§4.2) — live on the platform tier (`eulen.services.models`, B4), because other blocks
read them; this package owns `announcements`, `announcement_dismissals`, `account_notices` and
`account_notice_deliveries` (`retention.models`), which nothing else reads.

**Three properties this package exists to hold, each of which would be easy to break:**

1. **Nothing is fabricated to fill a surface.** Idle receives no dashboard payload at all
   rather than an empty one (§17.1); a week with nothing worth reporting generates no
   recap and fires no notification (§17.3); a widget with no source is absent rather than
   zeroed.
2. **A broken streak is never pushed as a loss.** §17.2 makes that an enum property
   rather than a convention — `NotificationCategory` contains no member that could
   express one — and the streak is computed in the **student's local day**, because a UTC
   boundary would fabricate a broken streak for a 1am session.
3. **A notification is durable first and delivered second** (§17.4, §32.56). The row is
   written before either channel is attempted, so an unreachable mail provider or an
   unreachable Redis costs a delivery rather than the fact.

**What this module exports, and what it does not.** Nothing. Modules here import from
`accounts`, `chat`, `inference` and the platform tier beneath them, and the worker and the
application wire this package's parts in (its share of §25.4's account export,
`retention.account_rows`; its account-deletion hook, `announcements.departure`) — so
re-exporting anything through this file would only widen what an import of the package
pulls in. Callers import the module they need by its own path, which is what every wiring
site in this backend already does.
"""

from __future__ import annotations

__all__: list[str] = []
