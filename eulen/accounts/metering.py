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

**The cost ledger is two tables, at two grains.** `credit_ledger` is one row per metered
*action* — what was held, what was charged, what was returned — and `ledger_lines` is one
row per *cost*: every model call, vendor call and second of transcribed audio an action
caused, with the catalogued price it was charged at (`price_version`), the model that
actually served it, and whether the student or Eulen paid for it. An action's charge is the
sum of its student lines, exactly; nothing about it is estimated after the fact. Tinybird
still receives one row per cost for the aggregate views (§25.2), and platform calls with no
student at all (§18.9 Group A) reach only Tinybird, because a row here always has a student.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import (
    Boolean,
    ForeignKeyConstraint,
    Index,
    Numeric,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, mapped_column

from eulen.data.base import Base, UnknownEnumValue, UserScopedMixin, native_enum, read_tolerant_enum

CREDIT_PRECISION: Final = 18
CREDIT_SCALE: Final = 6
"""Precision of every credit column: the micro-credit, $10⁻⁹ (`eulen.accounts.pricing.units`).

`numeric`, never a float, and §4.2 says so for `credit_buckets.balance`. A charge is the
exact cost of an action rounded up to the micro-credit, and a binary float accumulates a
residue over thousands of debits that eventually shows up as a balance that will not reach
zero, or one that overdraws by a hundredth of a credit.
"""

COST_PRECISION: Final = 18
COST_SCALE: Final = 10
"""Precision of every dollar column.

Ten decimal places because a single model call costs a small fraction of a cent, and
because catalogued rates carry at most four decimal places per million tokens
(`eulen.accounts.pricing.catalog.MAX_RATE_PLACES`) — so every token cost is exact here, and no cost
this ledger records was rounded on its way in.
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
    """The metered actions (§18.3).

    A closed enum because each has a decided pool and a decided way of being held and
    charged, and a metered action that has neither is an unpriced action. What an action
    *costs* is never a property of the enum: every one is charged exactly what its calls
    cost at catalogued prices (`eulen.accounts.pricing`). Phase 5 onward maps a request to one of
    these; nothing invents a new kind of spend at a call site.
    """

    REASONING_MESSAGE = "reasoning_message"
    """One chat message, at whichever reasoning level it was sent (§9.5, §18.3).

    One action for every level, because the served model decides the levels
    (`accounts.reasoning`) and a closed enum of them would make a model change a migration.
    The level a turn was held for and sent at is recorded on each of its ledger lines
    (`LedgerLine.reasoning_level`) and in its analytics dimensions
    (`ledger.TurnDimensions.reasoning_level`). **[DECIDED — founder, 2026-11-07]**"""

    COUNCIL_DELIBERATION = "council_deliberation"
    ATTACHMENT_PROCESSING = "attachment_processing"
    DEEP_RESEARCH = "deep_research"
    WEB_SEARCH_CALL = "web_search_call"
    AGENT_TASK = "agent_task"
    """One agent-task run's own dispatch (§14, Phase 10) — a monitoring check or a
    deadline-prep assembly pass. A parallel-research task that launches a real Deep Research
    run holds `DEEP_RESEARCH` for that run instead; this is the charge for the shapes nothing
    else covers."""

    LIBRARY_INDEXING = "library_indexing"
    """Embedding Library material that did not arrive as an upload — a pinned passage, a
    reference-manager import (§16.1, `eulen.workspace.indexing`). An upload's own embeddings
    are part of its `ATTACHMENT_PROCESSING`."""

    MEMORY_EMBEDDING = "memory_embedding"
    """Embedding a fact the student wrote or corrected in the memory panel (§11.4, §18.9).
    A fact the memory judge remembered is embedded as its turn's post-turn work instead."""

    WRITER_DRAFT = "writer_draft"
    """One assistant edit in the workspace: §16.2's drafting into a document, and §16.3's card
    generation (founder decision 2026-10-13).

    **Its own action rather than `AGENT_TASK`, and the difference is the tier gate.** Drafting
    and cards are *workspace* capabilities — `EULEN_UX_BLUEPRINT.md` §10.2 gives Idle prose
    drafting and §16.2 gives Plus, Pro and Max all three sub-editors — while `agent_tasks` is
    Max's alone (§14.1). Charging a draft as an agent-task run would have made the document
    canvas a paid tier's feature under the name of one the blueprint grants at every tier.

    No capability gate of its own, and it draws the general pool, exactly as a chat message
    does: what gates it is the *editor's* entitlement (`entitlements.writer`, checked by the
    route) and the student's own window. It is a one-shot structured call, so it is not a
    message and carries no post-turn retention."""


ACTION_POOL: Final[dict[Action, Pool]] = {
    Action.REASONING_MESSAGE: Pool.GENERAL,
    Action.COUNCIL_DELIBERATION: Pool.GENERAL,
    Action.ATTACHMENT_PROCESSING: Pool.GENERAL,
    Action.DEEP_RESEARCH: Pool.GENERAL,
    Action.WEB_SEARCH_CALL: Pool.WEB_SEARCH,
    Action.AGENT_TASK: Pool.GENERAL,
    Action.LIBRARY_INDEXING: Pool.GENERAL,
    Action.MEMORY_EMBEDDING: Pool.GENERAL,
    Action.WRITER_DRAFT: Pool.GENERAL,
}
"""Which budget each action draws.

§18.2 is explicit that **Deep Research and Council draw the general pool, not a
dedicated allowance** — a table rather than a rule with exceptions, so the one action
that differs is visible on its own line instead of inside an `if`.
"""


class Attribution(StrEnum):
    """Who pays for one cost (§18.9).

    **Users bear the costs of their own actions, without exception, and the company absorbs
    only its own failures** (founder, 2026-09-27). Every line names one of the two, and a
    `PLATFORM` line names its `AbsorbedCause` — so what Eulen absorbs is a closed, summable
    list rather than whatever did not get charged.
    """

    STUDENT = "student"
    """Work that fulfils the student's request, charged to them exactly."""

    PLATFORM = "platform"
    """Work the student caused that Eulen absorbs because it corrects Eulen's own failure."""


class AbsorbedCause(StrEnum):
    """Why Eulen, not the student, paid for a cost (§18.9 Group B). A closed list."""

    CITATION_REGENERATION = "citation_regeneration"
    """§10.12's one corrective regeneration: Eulen's answer cited what its sources did not
    say, and fixing that is Eulen's cost."""

    STRUCTURED_RETRY = "structured_retry"
    """A structured-output attempt whose output did not validate and was thrown away
    (§9.6). At most one per structured call."""

    FAILED_ACTION = "failed_action"
    """Work that failed on Eulen's or the provider's side: the calls an action had already made
    when it failed (§20.5), an attempt nobody answered (§32.110), work done again because its
    result was lost (`CreditService.record_work`, a resumed run). A student is never charged for
    what did not complete for a reason that was not theirs."""


class FailureCause(StrEnum):
    """Why a provider call that failed, failed (§20.5, §25.3). A closed list.

    **The diagnostic half of a failure, and the half no client ever reads.** `ErrorCode` is
    what a student is told; this is what an operator needs in order to tell a rejected
    request from a timeout, without either of them being handed the provider's own error
    text — which §21.1 keeps out of durable storage and §4.6 would then retain forever.

    It exists because nothing recorded the difference. Every failed generation wrote
    `provider_unavailable` and no more, so the 109 failed turns of `eval/thinking/runs`
    could not be classified after the fact and their real causes — a `402` spend limit and
    a lost Redis connection — had to be recovered from a prose report rather than from the
    rows that recorded the failures.

    Classified from Eulen's own exception taxonomy by `inference.client.failure_of`, and
    **each member is reachable**: only `unknown` is a catch-all, and it says so rather than
    picking a plausible neighbour for a failure the taxonomy cannot name.
    """

    TIMEOUT = "timeout"
    """The provider did not answer inside the request timeout, or a stream did not finish
    inside its deadline. One member for both, because §20.5 makes them one fact to a caller
    and the clock that noticed it is an implementation detail."""

    BUSY = "busy"
    """A `429`. Transient, and not an outage — `ProviderBusyError` is excluded from §20.5's
    breaker for the reason recorded there."""

    REJECTED = "rejected"
    """A 4xx that retrying cannot fix: a malformed request, an unsupported parameter, a
    `402` balance or spend limit, or a rejected credential. Eulen's own error rather than
    the provider's, which is the whole reason it has to be separable from an outage."""

    SERVER = "server"
    """A 5xx. The provider understood the request and failed to serve it."""

    CONNECTION = "connection"
    """The endpoint could not be reached, or the connection ended before the response did."""

    WIRE_CONTRACT = "wire_contract"
    """The call answered and broke a rule §9.3 requires of it — no `usage` block, or no
    choices — so §18.6 has nothing to settle it against."""

    EMPTY_RESPONSE = "empty_response"
    """The call completed and carried no answer text and no tool call.

    Distinct from `wire_contract`, which is a response missing a *field* this backend
    needs: this one is well-formed and says nothing, and the student is told
    `empty_response` because it is worth retrying rather than an outage."""

    CREDENTIAL = "credential"
    """The credential named by `INFERENCE_API_KEY` did not resolve to a well-formed key."""

    NOT_CONFIGURED = "not_configured"
    """No endpoint or model is configured, so no call was attempted (§32.44)."""

    COST_CEILING = "cost_ceiling"
    """The call was not made: its worst case did not fit the student's 31-day cost ceiling
    (§32.108). Nothing reached the provider, so this is a limit rather than an outage."""

    UNKNOWN = "unknown"
    """The boundary caught something this taxonomy does not classify. Named rather than
    omitted, so the sum of the other members is never silently short."""


class LineKind(StrEnum):
    """What a ledger line measures."""

    MODEL_CALL = "model_call"
    """One language-model or embedding call, priced from its `usage` block."""

    VENDOR_CALL = "vendor_call"
    """One call to a vendor that bills per request or per page (§18.9 Groups C, F)."""

    TRANSCRIPTION = "transcription"
    """Seconds of transcribed audio, priced per second (§7.6)."""


def _credits() -> Numeric[Decimal]:
    return Numeric(CREDIT_PRECISION, CREDIT_SCALE)


def _dollars() -> Numeric[Decimal]:
    return Numeric(COST_PRECISION, COST_SCALE)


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

    window: Mapped[Window] = mapped_column(native_enum(Window, "credit_window"), nullable=False)

    balance: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """Credits available at `last_refill_at`, before any refill since.

    **May be negative.** An action is charged what it cost, and one that cost more than it
    held is debited the difference after it finishes (§18.6); the balance then refills back
    through zero at the window's ordinary rate, and nothing is admitted until it can afford
    a hold again. How far negative is bounded by the per-call output caps and
    `metering_max_concurrent_actions`.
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
    """Purchased credits remaining, consumed at current cost (founder, 2026-09-27).

    **May be negative**, for two reasons and no others: an overage-funded action that cost
    more than its hold, and a refunded or disputed purchase whose credits were already
    spent (`billing.service`). A negative balance admits nothing; the next purchase repays
    it first."""

    purchases_blocked_at: Mapped[datetime | None] = mapped_column(default=None)
    """When a lost payment dispute ended this account's ability to buy overage (§18.7).

    Set by `billing.service` when Stripe reports a dispute on an overage purchase closed as
    lost, and read in two places that must agree: the purchase route refuses, and a block's
    refusal stops offering overage it could not sell."""


class MovementState(StrEnum):
    """Whether one economic effect has reached the live balances (§4.4, §23.3)."""

    PENDING = "pending"
    """The intent is durable and the effect has not been observed to land. Not a failure —
    the apply runs after the authorising transaction commits, and the sweeper retries
    anything a crash left in between."""

    APPLIED = "applied"
    """The effect is on the live balances and the mirror matches them. Terminal; no code
    path moves a row back, because a movement is never un-applied — a reversal is a second
    movement with its own `op_id`."""

    REFUSED = "refused"
    """The effect was asked for and the bucket said no, so nothing moved. Terminal, and only
    reachable by the movement kinds that carry a decision (§18.7).

    **A refusal is an answer, not an error.** The admission and top-up movements are the
    only effects whose outcome is not known when they are recorded: whether the source can
    afford them is what the script decides. Recording the refusal is what stops the sweeper
    from asking again — a hold whose window had refilled by the next sweep would otherwise
    be admitted minutes after its caller was told it could not be, and the retry would
    succeed against a request that had already been refused."""


class MovementKind(StrEnum):
    """What a movement's `amount` asks of the bucket, and therefore how it lands (§18.5).

    The distinction is whether the effect is **owed** or **asked for**. An owed effect is
    one a transaction has already authorised — a purchase's grant, a refund's clawback, a
    settle's return — and it lands unconditionally. An asked-for effect is an admission or a
    top-up: it is recorded before the work begins, and the bucket decides whether it can be
    afforded. Only the asked-for kinds can end `refused`.
    """

    ADJUST = "adjust"
    """A signed move that lands whatever the balances are: the billing layer's grants,
    refunds and disputes, and a settle's return or overrun. Never refused."""

    HOLD = "hold"
    """An admission's hold (§18.5). Debits `-amount` from whichever ledger can afford it — or,
    where the admission named one, from that ledger alone — and is what turns its
    `credit_ledger` row from `pending` into `reserved`, or into `released`, holding nothing,
    when it cannot. Like a top-up, it gives back what it took for an action that closed
    first."""

    TOP_UP = "top_up"
    """A stepped action's next step (§18.5). Debits `-amount` from the ledger the action
    already draws — never the other one — and adds it to the action's hold, so the refund a
    settlement makes returns it to the ledger it came from."""


class BalanceMovement(Base, UserScopedMixin):
    """One economic effect on a student's ledger, as a durable intent (§4.4, §18.6, §23.3).

    **The outbox for money.** The row is inserted in the same transaction as the write that
    authorises its effect — the purchase, the refund, the settle — so the two commit and
    roll back together. Only after that commit does anything touch Redis
    (`eulen.accounts.movements`), which is what makes the effect survive a rollback, a
    crash between the two writes, and a replayed Stripe delivery: without this row a
    rollback took the guard away and left the balance moved.

    **`op_id` is the operation's name.** `grant:{checkout_session}`,
    `refund:{payment_intent}:{target}`, `settle:{reservation}` — the business-stable
    identity of the effect, unique, so a redelivered event reaches this row and no-ops
    instead of crediting a student twice. A fresh UUID per insert would be a table that
    records every attempt at an effect rather than every effect.

    **Zero is a real amount.** A settle whose work cost exactly what it held returns
    nothing and still has a mirror to refresh; the row records the non-move so the apply
    refills and writes the bucket back. Silence would leave the mirror at whatever the last
    non-zero effect happened to leave it at.
    """

    __tablename__ = "balance_movements"
    __table_args__ = (
        # The apply and §25.2's history read the same rows two ways, and neither can be
        # served by the primary key alone.
        Index("ix_balance_movements_state_created_at", "state", "created_at"),
        Index("ix_balance_movements_user_id_created_at", "user_id", "created_at"),
        UniqueConstraint("op_id", name="uq_balance_movements_op_id"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_balance_movements_user_id_users"),
        ForeignKeyConstraint(
            ["reservation_id"],
            ["credit_ledger.reservation_id"],
            name="fk_balance_movements_reservation_id_credit_ledger",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    op_id: Mapped[str] = mapped_column(nullable=False)
    """The operation's stable name, and the thing a replay hits. See the class docstring."""

    kind: Mapped[MovementKind] = mapped_column(
        native_enum(MovementKind, "balance_movement_kind"),
        default=MovementKind.ADJUST,
        nullable=False,
    )
    """Whether this effect is owed or asked for (`MovementKind`), which is what decides how
    the apply lands it — unconditionally, or through the check that can refuse it."""

    reservation_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    """The action this effect belongs to, for the kinds that move an action's hold.

    A hold is the row a reservation is opened with, before the bucket has agreed to it, so
    there is nothing else for it to name; a top-up extends the row its action already has.
    Null for every effect that is not about one action's hold — a grant, a refund, a dispute,
    a settle — where the reservation appears in `op_id` and in `reference` instead, because
    those effects are addressed by an action rather than *of* one.

    A real foreign key rather than a name in `reference`: the apply writes the row this
    points at, and a hold whose action does not exist is a row that must not be applied."""

    pool: Mapped[Pool | None] = mapped_column(native_enum(Pool, "credit_pool"), nullable=True)
    """Which window pair this effect lands on. Null when it lands on the overage ledger and
    no action named one: purchased credits are one balance per account, not per pool
    (§18.7), so a grant, a refund or a dispute has no pool to record. Denormalised for the
    same reason `CreditLedgerEntry.pool` is: a later change that moved an action between
    pools must not silently rewrite what an already-applied row meant."""

    from_overage: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    """Whether the effect lands on the purchased-credit ledger instead of the two windows,
    or null where the bucket decides which ledger the effect draws.

    Decides which keys the script touches and therefore which mirror rows the apply writes
    back — never both. A spend that drew purchased credits returns there, and a window
    spend returns to its windows, so a refund never converts one kind of credit into the
    other (§18.7).

    **Null is one kind's answer, not an absence of one.** An owed effect names its ledger:
    the transaction that authorised it knows which one. An admission's hold usually does not —
    §18.7's check order is what picks, taken then and there — so the row says it is yet to be
    decided and the apply writes the script's answer onto both this row and the action's ledger
    row. The exception is an admission the cost gate refused, which purchased credits alone may
    pay for (§32.107): it records `true` and draws nothing else.
    Nothing else can be booked in the meantime: the action's row is `pending` until then, and
    a `pending` row is not a hold any refund, settlement or stranded sweep treats as open."""

    amount: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """The signed effect, in credits. Positive is a grant or a return; negative is a clawback
    or a charge. May take a balance below zero — a refunded purchase whose credits were
    already spent."""

    capacity_5h: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    capacity_5d: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """The two window capacities the effect was authorised under, or null where the caller
    named no plan.

    **An effect is applied in the unit it was recorded in.** A hold's return is the inverse
    of the spend that placed it, and a spend is admitted against the capacities of the plan
    in force at that instant. Applying the return against capacities read anew at apply time
    is arithmetic in a different unit: under a capacity lower than the one the spend used,
    the return is clamped and the student loses credits they legitimately held, and the
    reserve-then-settle round trip no longer nets to the action's charge. Applied against
    the recorded pair, it always does.

    They are also how a plan change reaches the durable record: the apply writes these
    capacities onto the mirror rows beside the balance, so the ledger is re-denominated by
    the first effect queued after the change rather than by a report nobody runs.

    Null where the effect only moves the overage ledger — a grant, a refund, a dispute —
    because those touch neither window (`eulen.accounts.movements`).
    """

    state: Mapped[MovementState] = mapped_column(
        native_enum(MovementState, "balance_movement_state"), nullable=False
    )

    reference: Mapped[str | None] = mapped_column(default=None)
    """What the effect was about, for a human reading the row: the checkout session, the
    payment intent, the reservation. Not the identity — `op_id` is — and not a foreign key,
    because the thing it names is usually in another system."""

    effective_at: Mapped[datetime] = mapped_column(nullable=False)
    """The instant the effect is as-of.

    The bucket's monotone clock runs forward from here and the refill is computed to it,
    never past it: a movement applied late must not look like it landed late (§18.4)."""

    applied_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the effect was observed to land on the live balances, which is when the mirror
    was written to match. Null while `state` is `pending`, and null for a `refused` one: a
    refusal landed nothing, so the instant it was decided is not a landing."""


class LedgerStatus(StrEnum):
    """Where a metered action is in the hold-then-charge cycle (§18.5, §18.6)."""

    PENDING = "pending"
    """The action's row exists and the bucket has not yet agreed to the hold.

    **The first phase of an admission, and it exists for one reason: the two stores cannot
    be written atomically.** The row has to be durable *before* the debit, or a process that
    dies between them leaves credits gone with no record of why; and the debit has to come
    after the commit, or a transaction that rolls back leaves the credits gone anyway. So
    the row is committed first, in this state, and the hold's movement turns it into
    `reserved` (allowed) or `released` (refused) once the bucket has answered.

    Nothing is held while a row is `pending`, and only its own admission may move it: the
    movement as it lands, or `CreditService.reserve` closing it when its caller will never
    have the answer. `settle`, `release`, `extend_hold` and `stranded` all require `reserved`,
    so a hold that was never granted cannot be refunded by any of them. The row is not left
    behind by a crash either — its movement is `pending` too, and the sweeper lands it
    (`eulen.accounts.movements`)."""

    RESERVED = "reserved"
    """Credits are held; the work has not finished. A row resting here after a process
    died is what the release path exists to find."""

    SETTLED = "settled"
    """The work completed and was charged exactly. A chat turn may still hold a retention
    for its post-turn work (`retained_credits`) until `retention_closed_at`."""

    RELEASED = "released"
    """Nothing is held and nothing was charged, for one of two reasons.

    The work failed on Eulen's or the provider's side, or never started, and the hold was
    returned (§18.5); or the admission the row was opened for was refused, or ended before
    its caller had the answer, so there was never a hold to return
    (`ledger.void_reservation`). The two are told apart by `held_credits`: such an admission
    was never granted one and records zero, while a released action keeps the hold it was
    given and the amount is returned from it."""


class CreditLedgerEntry(Base, UserScopedMixin):
    """§4.2's `credit_ledger`: one row per metered action (§18.6, §25.2).

    Append-only in the sense that matters — no row is ever deleted and no row's identity
    changes — while the settlement columns are filled in when the action completes,
    because that *is* the hold-then-charge cycle. What the action cost, item by item, is in
    `ledger_lines`; this row is the action's account: held, charged, overrun, returned.
    """

    __tablename__ = "credit_ledger"
    __table_args__ = (
        # §18.6: every call an action causes carries its `reservation_id`, so the id has to
        # be unique and has to be the thing settlement and release are addressed by.
        # Unique rather than the primary key so the row keeps the schema-wide UUID primary
        # key convention.
        UniqueConstraint("reservation_id"),
        # Read two ways and both are frequent: "this student's recent spend" and "their
        # actions still in flight" for the concurrency limit, served by the composite; and
        # "everything settled in this window" for §25.2's reconciliation.
        Index("ix_credit_ledger_user_id_created_at", "user_id", "created_at"),
        Index("ix_credit_ledger_settled_at", "settled_at"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_credit_ledger_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    reservation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The handle an action is charged or released by, and the key every call it causes —
    and every ledger line — is attributed to (§18.6). Minted when the hold is taken, so the
    caller holds it before any expensive work begins."""

    action: Mapped[Action] = mapped_column(native_enum(Action, "credit_action"), nullable=False)
    pool: Mapped[Pool] = mapped_column(native_enum(Pool, "credit_pool"), nullable=False)
    """Which budget this action drew. Denormalised from `ACTION_POOL` deliberately: a
    later change that moved an action between pools must not silently rewrite what an
    already-settled row means."""

    status: Mapped[LedgerStatus] = mapped_column(
        native_enum(LedgerStatus, "credit_ledger_status"), nullable=False
    )

    credit_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 9), default=None)
    """What one credit on this row was worth in dollars.

    `eulen.accounts.pricing.units.CREDIT_USD` on every row written since the credit was fixed at
    $0.001 (2026-09-27). Null on a row written before, under the weighted model, whose
    credits were weights rather than dollars — left unstated rather than backfilled with a
    unit nobody recorded, so a historical charge is never reinterpreted in a later one."""

    held_credits: Mapped[Decimal] = mapped_column("estimated_credits", _credits(), nullable=False)
    """What was held before the work began, including every top-up a stepped action took
    (§18.5). A prediction, and refunded down to the charge.

    Stored in the column the weighted model named `estimated_credits` — which is what a hold
    is — because §30.4 keeps every migration readable by the previous release, and renaming
    a column in place is the one change that release cannot survive."""

    from_overage: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """Whether purchased credits paid for this action (§18.7).

    **Read only once the row is no longer `pending`.** The bucket decides this at admission
    (§18.7's check order), which is a phase after the row is written, so the apply sets it
    in the same write that makes the row `reserved` — the column's `false` default is a
    placeholder for a decision not yet taken, never a claim about a hold that exists.

    **What a refund needs and cannot infer.** A hold is returned to the ledger it came
    from, and an overage credit returned to a rolling window would be a purchase silently
    converted into an allowance. From Phase 9 onward a *job* closes holds a *request*
    opened, so the fact has to survive the queue boundary.
    """

    charged_credits: Mapped[Decimal | None] = mapped_column(
        "settled_credits", _credits(), default=None
    )
    """What the student was charged: the exact sum of this action's student lines, or null
    until it settles. Equal to `held - returned + overrun` by construction. Stored in
    `settled_credits` for the reason `held_credits` keeps its column (§30.4)."""

    overrun_credits: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """How far the charge exceeded the hold, debited after the work finished (§18.6).
    Monitored: a persistently non-zero rate means holds are sized too tight (§25.3)."""

    real_cost_usd: Mapped[Decimal | None] = mapped_column(_dollars(), default=None)
    """The student's cost in dollars: the sum of their lines, at catalogued prices."""

    absorbed_usd: Mapped[Decimal | None] = mapped_column(_dollars(), default=None)
    """What Eulen absorbed for this action: the sum of its platform lines (§18.9)."""

    unaccounted_credits: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """The most this action can have spent that no line can now price, or null (§24.3.1).

    **The bound on a call whose outcome died with its process.** A hard kill leaves the action's
    hold to be swept (`release_stranded`), and such an action may have been billed by the
    provider for a call that never reported — so its lines cannot say what it cost, and the row
    would otherwise assert `absorbed_usd = 0`, which is a *claim* where nothing was measured.
    What is durable in that case is the hold itself, because `open_reservation` writes it before
    the work starts and §30.4 keeps it readable forever: the swept release records the hold less
    whatever the action did manage to record, which is the most it can have spent and no more.

    What the work reports late comes out of it (`CreditService._write_late`), because a bound
    beside the measured cost would count it twice. The rest stays: another call may still have
    been billed.

    Deliberately **not** folded into `absorbed_usd`: that column is and stays the sum of the
    action's platform lines, so a reader can tell a measured cost from an upper bound. These
    credits therefore never count against a student's absorbed budget
    (`ledger.absorbed_since` sums lines) — the bound exists for reconciliation, not for the
    budget.
    """

    usage_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_cached_input_tokens: Mapped[int | None] = mapped_column(default=None)
    usage_output_tokens: Mapped[int | None] = mapped_column(default=None)
    """Token counts summed across the student's model-call lines (§25.2).

    Cached input is kept apart from input rather than folded in, because the
    cached-vs-uncached ratio is itself a monitored metric — a drop in it is a prefix-
    cache regression, which is a silent cost increase (§25.3).
    """

    settled_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the action settled or was released. Null while it is still held, and for an
    admission that never held anything."""

    retained_credits: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What a settled turn kept back for its post-turn work (§11.3), or null."""

    retention_charged_credits: Mapped[Decimal | None] = mapped_column(_credits(), default=None)
    """What that post-turn work was charged so far, against the retention."""

    retention_closed_at: Mapped[datetime | None] = mapped_column(default=None)
    """When the retention's remainder was returned, or null while it is open."""


class CallExposure(Base, UserScopedMixin):
    """`call_exposures`: money a student's action has committed to and the ledger cannot yet
    name (§32.108).

    **The other half of the 31-day ceiling.** `ledger_lines` says what has been spent; this
    says what could still be spent by work already under way, at the worst the work can cost.
    A row is written, under the student's admission lock, before a provider call leaves, and
    it is gone once the call's real cost is on the ledger — so at every instant the sum of the
    two is an upper bound on what the student has cost, and a call that would take that sum
    past the ceiling is never made.

    **A row per call rather than a column on the action**, because one action can have several
    calls in flight (Council's takes), a call can outlive the action's own settlement (the
    memory judge runs against a turn already settled), and a call whose process died has to
    be findable on its own to be turned into a recorded unknown.
    """

    __tablename__ = "call_exposures"
    __table_args__ = (
        Index("ix_call_exposures_reservation_id", "reservation_id"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_call_exposures_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    reservation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The action this call belongs to. Not a foreign key, for the reason
    `credit_ledger.reservation_id` is not one."""

    credits: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """The most this call can cost: its prompt's bound uncached plus its output cap."""


class LedgerLine(Base, UserScopedMixin):
    """`ledger_lines`: one row per cost an action caused (§18.6, §18.9, §25.2).

    **The unit of audit.** Every line records what was consumed (tokens, pages, requests,
    seconds), which catalog entry priced it (`price_version`, resolvable with
    `PriceCatalog.by_version` forever, because the catalog is append-only), the exact dollar
    cost, the credits it charged, and who paid. So any historical charge can be recomputed
    from its lines alone, and a discrepancy between what was charged and what the catalog
    says is a query rather than an investigation.

    Append-only: a line is written once and its cost never changes. Its payer changes only ever
    to Eulen (`eulen.accounts.ledger.absorb_lines`), in two cases: an action released after a
    failure on Eulen's side, and work an interrupted run lost and does again.
    """

    __tablename__ = "ledger_lines"
    __table_args__ = (
        # A line is written at most once per step of an action, whatever retries the job
        # that recorded it (§24.3's at-least-once execution).
        UniqueConstraint("reservation_id", "step_key"),
        Index("ix_ledger_lines_reservation_id", "reservation_id"),
        # The absorbed-budget read: one student's platform lines in a trailing window.
        Index(
            "ix_ledger_lines_user_id_attribution_occurred_at",
            "user_id",
            "attribution",
            "occurred_at",
        ),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_ledger_lines_user_id_users"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    reservation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    """The action this cost belongs to. Not a foreign key, for the reason
    `credit_ledger.reservation_id` is not one: append-only history must outlive whatever
    it refers to."""

    step_key: Mapped[str] = mapped_column(nullable=False)
    """This line's identity within its action — what makes a retried recording a no-op."""

    kind: Mapped[LineKind | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(LineKind, "ledger_line_kind"), nullable=False
    )
    attribution: Mapped[Attribution | UnknownEnumValue] = mapped_column(
        read_tolerant_enum(Attribution, "ledger_attribution"), nullable=False
    )
    cause: Mapped[AbsorbedCause | UnknownEnumValue | None] = mapped_column(
        read_tolerant_enum(AbsorbedCause, "absorbed_cause"), default=None
    )
    """Why Eulen absorbed this line; null on every student line."""

    purpose: Mapped[str] = mapped_column(nullable=False)
    """§9.4's purpose for a model call; the purpose the work served for a vendor call."""

    provider: Mapped[str | None] = mapped_column(default=None)
    model_requested: Mapped[str | None] = mapped_column(default=None)
    model_served: Mapped[str | None] = mapped_column(default=None)
    """The model the provider reports having run, which is what the line is priced by."""

    service_tier: Mapped[str | None] = mapped_column(default=None)
    reasoning_level: Mapped[str | None] = mapped_column(default=None)
    """The reasoning level a model call was sent at (`accounts.reasoning`); null for a call
    sent without one — an embedding, a rerank, a transcription — and for every vendor line."""

    served_model_priced: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("true"), nullable=False
    )
    """False where the served model had no catalogued price and the call was priced at the
    requested model's rate instead (`eulen.accounts.pricing.meter`)."""

    vendor: Mapped[str | None] = mapped_column(default=None)
    units: Mapped[int | None] = mapped_column(default=None)
    input_tokens: Mapped[int | None] = mapped_column(default=None)
    cached_input_tokens: Mapped[int | None] = mapped_column(default=None)
    output_tokens: Mapped[int | None] = mapped_column(default=None)
    audio_seconds: Mapped[int | None] = mapped_column(default=None)

    estimated: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """True where the measure is an estimate rather than the provider's report: a stream stopped
    before the provider's `usage` block arrived (§18.5), or an attempt nobody answered, at the
    most it could have cost (§32.110)."""

    post_turn: Mapped[bool] = mapped_column(
        Boolean, server_default=sql_text("false"), nullable=False
    )
    """True where this cost is work its turn caused after answering (§11.3) — the memory
    judge, the title, the memory embedding — which the turn's retention pays for.

    **Recorded, not derived.** The judge and the title could be recognised by purpose, but
    the memory embedding cannot: it is embedded with `Purpose.EMBEDDING`, the purpose an
    upload's chunks carry inside their own turn. So the path that charged it says so here
    (`accounts.ledger.Line.post_turn`), and a turn's retention can be recomputed from its
    lines alone — the same audit §18.6's exactness rests on for the charge itself.

    Lines written before migration 0051 read as false. Every one of them was charged before
    the retention was measured against them, so none is misread as a cost the retention has
    to cover a second time."""

    price_version: Mapped[str] = mapped_column(nullable=False)
    """The catalog entry this line was priced by (`eulen/accounts/pricing/catalog.lock`)."""

    usd: Mapped[Decimal] = mapped_column(_dollars(), nullable=False)
    credits: Mapped[Decimal] = mapped_column(_credits(), nullable=False)
    """`usd` over the credit, rounded up to the micro-credit."""

    provider_request_id: Mapped[str | None] = mapped_column(default=None)
    occurred_at: Mapped[datetime] = mapped_column(nullable=False)
    """When the call started — the instant its price was looked up at."""
