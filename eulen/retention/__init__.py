"""Retention surfaces.

§1 area 8 — §17. Established in Phase 12.

Dashboard, streak, the weekly recap and notifications.

Status is earned and real or it is not shown (`CLAUDE.md` §5.4): a streak is computed
from actual usage and never inflated, and a recap reflects only what the student
actually did. Dormancy is computed from current entitlement at use time, never
materialised by a destructive write (§32.58), so a downgrade pauses rather than deletes
and a re-upgrade resumes exactly.

Owns `notifications`, `recaps` (§4.2).

No code yet: Phase 1 establishes the boundary, not the contents.
"""
