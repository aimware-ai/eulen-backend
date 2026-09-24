"""The metering schema: the two pools, the overage ledger, and the cost ledger (§4.2,
§18, §25.2).

**Two pools, and §4.2 gives them two tables.** `credit_buckets` holds the general pool —
text, attachments, Council, Deep Research — and `web_search_quota` holds the separate
web-search budget. They have the same shape, which is exactly what §18.2 asks for ("the
same token-bucket mechanism ... over the same 5-hour and 5-day windows — a third and
fourth bucket keyed to the same user, not a different algorithm"), so they share a
mixin rather than a table. One table with a `pool` discriminator would have been less
schema; two tables is what §4.2 specifies, and it is also what makes the two budgets
independent at the storage layer rather than by convention — the UI shows two bars
(§18.2), and so does the database.

**Postgres is the mirror, Redis is the hot path.** §18.4 puts the atomic
check-and-deduct in a Redis Lua script and mirrors balances here on settle, so a Redis
flush degrades to a re-read from Postgres rather than granting unlimited usage (§4.4).
These rows are therefore authoritative-on-recovery rather than authoritative-per-request:
`buckets.py` seeds Redis from them and writes them back, and neither side is allowed to
be the only copy.

**The cost ledger is per metered action here, and per model call in Tinybird.** §25.2 is
precise about the split — "Ledger rows go to Postgres (`credit_ledger`, transactional,
per student) and to Tinybird (aggregate, per purpose), and the two are reconciled
nightly" — and §4.2 says `credit_ledger` is "one row per metered action". So a turn that
causes a router call, a memory-lifecycle judgement and the generation itself is **one**
row here carrying the totals, and three rows in Tinybird carrying the per-`purpose`
breakdown. Platform-borne calls (§18.9) have no student and no reservation, so they
appear only in the Tinybird stream; that is what "per student" versus "per purpose"
means, and it is why this table's `user_id` is non-null without an exception.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKeyConstraint,
    Index,
    Numeric,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from eulen.accounts.models import ReasoningTemperature
from eulen.data.base import Base, UserScopedMixin

CREDIT_PRECISION: Final = 18
CREDIT_SCALE: Final = 6
"""Precision of every credit column.

`numeric`, never a float, and §4.2 says so for `credit_buckets.balance`. Credits are
debited in fractional amounts — `w_aux`, a web-search call, an attachment each take a
fraction of a window — and a binary float accumulates a residue over thousands of debits
that eventually shows up as a balance that will not reach zero, or one that overdraws by a
hundredth of a credit. Six decimal places is well past the smallest weight in the model and
still far inside what `numeric` handles exactly.
"""

COST_PRECISION: Final = 18
COST_SCALE: Final = 10
"""Precision of `real_cost_usd`.

Ten decimal places because a single model call costs a small fraction of a cent — a
Low-reasoning message is a few ten-thousandths of a dollar — and rounding those to cents
would record every one of them as zero. The ledger exists precisely to sum them (§25.2).
"""


class Pool(StrEnum):
    """§18.2's two independent budgets.

    A student who is out of web search is **not** out of messages, and the product says
    so in two separate bars rather than one combined one. This enum is what keeps that
    true below the UI: every debit names its pool, and no code path can spend one budget
    on the other's behalf.
    """

    GENERAL = "general"
    """Text messages, attachments, Council and Deep Research (§18.2)."""

    WEB_SEARCH = "web_search"
    """Web-search calls, and nothing else (§18.2)."""


class Window(StrEnum):
    """§18.1's dual rolling windows.

    Values are the strings §18.8 requires a hard block to name, so the window that bound
    reaches the student as the same token the code branched on rather than through a
    second translation nobody reviews.
    """

    FIVE_HOURS = "5h"
    FIVE_DAYS = "5d"


WINDOW_SECONDS: Final[dict[Window, int]] = {
    Window.FIVE_HOURS: 5 * 60 * 60,
    Window.FIVE_DAYS: 5 * 24 * 60 * 60,
}
"""How long each window is, which is also its refill period.

A token bucket refills at `capacity / window`, continuously — not in a lump at a reset
instant (§18.4). That is what makes the structure a genuine rolling window with **zero
boundary effect by construction**, and it is what lets §18.8 compute an exact reset
instant rather than an estimate.
"""


class Action(StrEnum):
    """The metered actions of §18.3's weight table.

    A closed enum because every one of them has a decided weight and a decided pool, and
    a metered action that is neither is an unpriced action. Phase 5 onward maps a request
    to one of these; nothing invents a new kind of spend at a call site.
    """

    LOW_REASONING_MESSAGE = "low_reasoning_message"
    MEDIUM_REASONING_MESSAGE = "medium_reasoning_message"
    HIGH_REASONING_MESSAGE = "high_reasoning_message"
    COUNCIL_DELIBERATION = "council_deliberation"
    ATTACHMENT_PROCESSING = "attachment_processing"
    DEEP_RESEARCH = "deep_research"
    WEB_SEARCH_CALL = "web_search_call"
    AGENT_TASK = "agent_task"
    """One agent-task run's own baseline dispatch (§14, §18.9, Phase 10).

    Covers the lightweight task shapes with no dedicated weight of their own — a
    monitoring check, a deadline-prep assembly pass. A parallel-research task that
    launches a real Deep Research run reserves `DEEP_RESEARCH` for that run instead;
    this is not a second charge for the same work, it is the charge for the shapes nothing
    else prices."""


ACTION_POOL: Final[dict[Action, Pool]] = {
    Action.LOW_REASONING_MESSAGE: Pool.GENERAL,
    Action.MEDIUM_REASONING_MESSAGE: Pool.GENERAL,
    Action.HIGH_REASONING_MESSAGE: Pool.GENERAL,
    Action.COUNCIL_DELIBERATION: Pool.GENERAL,
    Action.ATTACHMENT_PROCESSING: Pool.GENERAL,
    Action.DEEP_RESEARCH: Pool.GENERAL,
    Action.WEB_SEARCH_CALL: Pool.WEB_SEARCH,
    Action.AGENT_TASK: Pool.GENERAL,
}
"""Which budget each action draws.

§18.2 is explicit that **Deep Research and Council draw the general pool, not a
dedicated allowance** — a table rather than a rule with exceptions, so the one action
that differs is visible on its own line instead of inside an `if`.
"""

MESSAGE_ACTION: Final[dict[ReasoningTemperature, Action]] = {
    ReasoningTemperature.LOW: Action.LOW_REASONING_MESSAGE,
    ReasoningTemperature.MEDIUM: Action.MEDIUM_REASONING_MESSAGE,
    ReasoningTemperature.HIGH: Action.HIGH_REASONING_MESSAGE,
}
"""Which metered action one chat message is, at each position of §9.5's dial.

§18.3 prices the three positions separately — 1, 1.3 and 1.9123 credits — so the dial is not
a modifier on one action but a selector among three, and this is the only place that
knows which is which. Phase 5's inference path reads it; nothing invents an action at a
call site.
"""


USER_TURN_ACTIONS: Final[frozenset[Action]] = frozenset(
    {
        Action.LOW_REASONING_MESSAGE,
        Action.MEDIUM_REASONING_MESSAGE,
        Action.HIGH_REASONING_MESSAGE,
        Action.COUNCIL_DELIBERATION,
        Action.DEEP_RESEARCH,
    }
)
"""The actions that are a **user-initiated turn**, and therefore carry `w_aux` (§18.3).

§18.3: "Every user-initiated turn additionally debits an auxiliary weight `w_aux`",
covering the router, the memory lifecycle judge, compaction, title generation and skill
suggestion — all of which descend from a turn.

Attachment processing and a web-search call are excluded because neither is a turn:
they are work a turn *contains*, and a turn that uploads a file and asks a question
would otherwise pay the auxiliary overhead twice for one router call.
"""


def _enum(python_type: type[StrEnum], name: str) -> Enum:
    """A native Postgres enum storing the members' values, not their names."""
    return Enum(
        python_type,
        name=name,
        native_enum=True,
        values_callable=lambda enum_type: [member.value for member in enum_type],
    )


def _credits() -> Numeric[Decimal]:
    return Numeric(CREDIT_PRECISION, CREDIT_SCALE)


class TokenBucketMixin:
    """§4.2's `credit_buckets` shape, shared by both pools.

    Every column §4.2 names for a bucket — `balance numeric`, `last_refill_at`,
    `capacity`, `refill_per_second` — plus the window it belongs to. The capacity is
    stored on the row rather than looked up from configuration at read time, and that is
    deliberate: a student whose tier changed mid-window must have their bucket resized by
    an explicit write that also decides what happens to the balance, not by a
    configuration read that silently reinterprets a number already in the ground.
    """

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    window: Mapped[Window] = mapped_column(_enum(Window, "credit_window"), nullable=False)

    balance: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """Credits available at `last_refill_at`, before any refill since.

    Never read on its own: a balance without its instant is a balance from an unknown
    time, and the refill between then and now is the whole mechanism.
    """

    last_refill_at: Mapped[datetime] = mapped_column(nullable=False)
    """The instant `balance` was accurate. Refill is computed forward from here."""

    capacity: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """The tier's allowance for this window, and the ceiling refill stops at."""

    refill_per_second: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """`capacity / window_seconds`. Stored rather than derived so a row is self-contained
    — the recovery path reads these rows without also needing to know which tier and
    which configuration produced them."""


class CreditBucket(Base, UserScopedMixin, TokenBucketMixin):
    """§4.2's `credit_buckets`: the general pool's two windows (§18.2)."""

    __tablename__ = "credit_buckets"
    __table_args__ = (
        UniqueConstraint("user_id", "window"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_credit_buckets_user_id_users"),
    )


class WebSearchQuota(Base, UserScopedMixin, TokenBucketMixin):
    """§4.2's `web_search_quota`: the separate web-search pool's two windows (§18.2).

    Structurally identical to `CreditBucket` and deliberately a different table. §4.2
    names it separately, and the separation is what makes "two independent budgets"
    (§18.2) a property of the schema rather than of the code that reads it.
    """

    __tablename__ = "web_search_quota"
    __table_args__ = (
        UniqueConstraint("user_id", "window"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_web_search_quota_user_id_users"),
    )


class OverageBalance(Base, UserScopedMixin):
    """§4.2's `overage_balances`: the third, non-time-based ledger (§18.7).

    **Topped up by purchase, never by refill.** It has no capacity, no window and no
    refill rate, which is why it is not a `TokenBucketMixin` — the check order is
    5h bucket → 5d bucket → overage, and only the first two are time-based.

    **One balance, shared by both pools.** §18.7 describes one ledger and nothing splits
    it per pool, so a student who has bought credits and then exhausts their web-search
    window keeps searching against those credits exactly as they keep messaging. A
    per-pool overage balance would be a second purchase decision to explain for no
    protection the first one does not already give.

    It lives with metering rather than with `billing` because §18.7 puts it **inside the
    enforcement check order**: this is the row the bucket engine reads on every refused
    request. `billing` owns the purchase that tops it up (`overage_purchases`), which is
    the half that is about money.
    """

    __tablename__ = "overage_balances"
    __table_args__ = (
        UniqueConstraint("user_id"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_overage_balances_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    balance: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """Purchased credits remaining. Never negative: the engine checks affordability
    before it debits, and a negative balance here would mean the check did not run."""


class LedgerStatus(StrEnum):
    """Where a metered action is in the reserve-then-settle cycle (§18.5, §18.6)."""

    RESERVED = "reserved"
    """Credits are held; the work has not finished. A row resting here after a process
    died is what the release path exists to find."""

    SETTLED = "settled"
    """The work completed and the reservation was reconciled against real usage."""

    RELEASED = "released"
    """The work failed or was cancelled, and the unused reservation was returned
    (§18.5). A student is never left charged for work that did not happen."""


class CreditLedgerEntry(Base, UserScopedMixin):
    """§4.2's `credit_ledger`: append-only, one row per metered action (§18.6, §25.2).

    Append-only in the sense that matters — no row is ever deleted and no row's identity
    changes — while the settlement columns are filled in when the action completes,
    because that *is* the reserve-then-settle cycle. A second row for the settlement
    would make "what did this action cost" a join that can return two answers.

    The gap between `estimated_credits` and `settled_credits` is a monitored metric
    (§25.3): a persistent divergence means the credit weights, or `w_aux`, no longer
    describe reality — which is exactly the condition §18.1's recalibration trigger
    exists to catch.
    """

    __tablename__ = "credit_ledger"
    __table_args__ = (
        # §18.6: every auxiliary call carries the triggering turn's `reservation_id`, so
        # the id has to be unique and has to be the thing settlement and release are
        # addressed by. Unique rather than the primary key so the row keeps the
        # schema-wide UUID primary key convention.
        UniqueConstraint("reservation_id"),
        # The ledger is read two ways and both are frequent: "this student's recent
        # spend" for §26.2's usage endpoint, and "everything settled in this window" for
        # §25.2's nightly reconciliation. One composite index serves the first; the
        # second gets its own below.
        Index("ix_credit_ledger_user_id_created_at", "user_id", "created_at"),
        Index("ix_credit_ledger_settled_at", "settled_at"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_credit_ledger_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    reservation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The handle §18.5's reservation is settled or released by, and the key every
    auxiliary call of the same turn is attributed to (§18.6). Minted when the
    reservation is taken, so the caller holds it before any expensive work begins."""

    action: Mapped[Action] = mapped_column(_enum(Action, "credit_action"), nullable=False)
    pool: Mapped[Pool] = mapped_column(_enum(Pool, "credit_pool"), nullable=False)
    """Which budget this action drew. Denormalised from `ACTION_POOL` deliberately: a
    later reweighting that moved an action between pools must not silently rewrite what
    an already-settled row means."""

    status: Mapped[LedgerStatus] = mapped_column(
        _enum(LedgerStatus, "credit_ledger_status"), nullable=False
    )

    estimated_credits: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """What was reserved before the work began — the action weight plus `w_aux` where
    the action is a user turn (§18.5)."""

    from_overage: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether purchased credits paid for this reservation (§18.7).

    **What a refund needs and cannot infer.** §18.6 returns an unused reservation to the
    ledger it came from, and an overage credit returned to a rolling window would be a
    purchase silently converted into an allowance. While a reservation was opened and closed
    inside one request that fact lived in memory; from Phase 9 onward a *job* closes
    reservations a *request* opened — an attachment ingested minutes later, and every
    long-running action after it — so the fact has to survive the queue boundary.

    Not named by §4.2's column list, for the reason `corpus_chunks.search_vector` is not:
    §4.2 names what a table is *for*, and this is what makes the release it already describes
    land in the right place.
    """

    settled_credits: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What the action actually cost, or null until it settles.

    **Never greater than `estimated_credits` in effect**, because §18.6's asymmetry is
    deliberate: a settled cost above the reservation is absorbed, never charged back.
    The measured figure is still recorded here in full — that is the number the
    recalibration reads — while what is returned to the bucket is the difference only
    when it is positive.
    """

    real_cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(COST_PRECISION, COST_SCALE), default=None
    )
    """The provider's real dollar cost for every model call this action caused (§25.2).

    The source of truth the margin math runs on. Credits are a user-facing abstraction
    whose relative weights move whenever the chat baseline moves; dollars do not
    (§18.3).
    """

    usage_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_cached_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_output_tokens: Mapped[int | None] = mapped_column(default=None)
    """Token counts summed across every model call attributed to this action (§25.2).

    Cached input is kept apart from input rather than folded in, because the
    cached-vs-uncached ratio is itself a monitored metric — a drop in it is a prefix-
    cache regression, which is a silent cost increase (§25.3).
    """

    settled_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the action settled or was released, or null while it is still reserved."""
