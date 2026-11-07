"""Tinybird: the append-only cost-ledger stream, and the nightly reconciliation read
(§4.5, §25.2).

**Two sinks, and they are not redundant** (§25.2). Postgres holds one `credit_ledger`
row per metered action — transactional, per student, and the record a support
conversation or a refund reads. Tinybird holds one row per **billed call**, carrying its
`purpose`, what it consumed and its real dollar cost, which is what makes §18.9's
platform-cost register summable item by item rather than an inventory. Postgres also holds
one `ledger_lines` row per call a student's action caused — the priced, attributed record
the charge was computed from — and the nightly reconciliation compares exactly that
population against this stream's user-attributed rows (`eulen.analytics.reconciliation`).

**Why this exists at all**, in §25.2's own words: Eulen's credit model "currently has no
verification mechanism at all" — it rests on an assumed token baseline, assumed
reasoning multipliers and an entirely assumed Deep Research amortization, and nothing separates
internal traffic from student traffic in the cost picture without this. The ledger is
what converts every one of those assumptions into a measurement at the recalibration
trigger.

**Platform-borne calls reach this stream and no bucket** (§18.9). A weekly recap
generation, a readiness probe that touches the inference endpoint, a citation-enforcement
regeneration — each has a `purpose`, none has a student, and none is charged to one.
`user_id` is therefore nullable here and non-null in Postgres, which is the same
distinction stated twice.

**An unconfigured Tinybird is a skipped sink, never a failed request** (§32.44).
Measuring cost must not be able to stop a student's turn: the Postgres ledger is the
transactional record either way, and a dropped analytics row costs a gap in an aggregate
rather than an unmetered action. Ingestion failures are logged and swallowed for exactly
that reason, and the reconciliation is what notices the gap.

**Every row carries `activity` as well as `purpose`** (§32.72, §4.5). The second
dimension is what makes §18.9's register — product cost and the eight Group D development
activities alike — one `GROUP BY` on one stream rather than two systems. See
`eulen/analytics/activity.py` for why it is a dimension and not a `purpose`.

**And every row declares its `cost_kind`, because not everything Eulen pays for is a model
call.** §25.2 was written when "one row per model call" and "one row per billed call" were
the same sentence. They stopped being the same the moment the ledger had to hold a page
read by Azure Document Intelligence, a Firecrawl request or a Brave search — none of which
produces a token count, all of which produce an invoice. Until this shipped the register
answered "what did the book library's OCR cost" with zero, and the zero meant "never
recorded" while reading as "free": §18.9 Group C names that item the largest single line on
the platform-cost register, so the understatement was largest exactly where it mattered
most.

The fix is one stream with a discriminated measure, not a second stream. `CostEvent`
carries the envelope every billed call shares — when, what for, which activity, which
student, which reservation, what it cost — and a `measure` that is either a `TokenMeasure`
or a `VendorMeasure`. Dollars sum across both, which is what makes "how much did activity X
cost" one question with one answer; tokens and vendor units are counted apart, because
adding a page to a token is not an operation. See `eulen/analytics/vendors.py` for the
vendor taxonomy and `eulen.accounts.pricing.catalog` for how a unit becomes a dollar.

**An unpriced vendor is recorded, not dropped, and never reported as free.** A deployment
that has not configured a vendor's unit price still records how many units it consumed, with
a null cost, and every aggregate carries `unpriced_vendor_units` beside its dollar total —
so a `$0.00` line is readable as "nobody priced this" rather than as "this was free". The
distinction is real in both directions: Azure's F0 tier genuinely bills nothing, and a
measured zero and an unknown must not look alike.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

import httpx2

from config.base import AppSettings
from eulen.accounts.events.activity import Activity, ActivityMisattributedError
from eulen.accounts.pricing.vendors import Vendor, VendorUnit, unit_for

logger = logging.getLogger(__name__)


class UnpricedModelCallError(ValueError):
    """A model call was recorded without a cost.

    Its own class rather than a bare `ValueError`, because it means something specific and
    actionable: an evaluation vendor may honestly be unpriced — nobody catalogued its rate —
    but a model call cannot, since the application refuses to start beside a model it cannot
    price (`eulen.accounts.pricing.readiness`). Reaching this is a defect in a recording path, and
    it wants a different response from a missing rate.
    """


EVENTS_PATH: Final = "/v0/events"
"""Tinybird's high-frequency append endpoint. NDJSON in, one row per line."""

QUERY_PATH: Final = "/v0/sql"
"""Tinybird's SQL endpoint, used only by the nightly reconciliation.

Never on a user-facing path. §4.5 is explicit that Tinybird is not queried where there
is a hard latency budget; the Dashboard reads pre-materialised rollups instead (§17.1).
"""

INGEST_TIMEOUT: Final = 5.0
QUERY_TIMEOUT: Final = 30.0
"""Timeouts, split because the two calls have opposite shapes: an append that must never
delay a turn, and a nightly aggregate that may legitimately take a while."""


class CostKind(StrEnum):
    """Which shape of cost a row carries (§25.2).

    **The discriminator, and the reason one stream can hold two cost shapes without either
    pretending to be the other.** A model call is measured in tokens and a vendor call in
    requests or pages, and both are priced by the catalog (`eulen.accounts.pricing`). Summing
    dollars across both is the whole point — "what did activity X
    cost" has one answer — but summing *tokens* across both would be summing a number
    against a blank, and summing units across both would be worse.

    Wire values, stable in §26.3's sense, and read back by the aggregates below.
    """

    MODEL_CALL = "model_call"
    VENDOR_CALL = "vendor_call"
    TRANSCRIPTION = "transcription"


MODEL_CALL_ROWS: Final = f"(cost_kind = '{CostKind.MODEL_CALL.value}' OR cost_kind = '')"
"""The SQL predicate selecting model-call rows, historical ones included.

**An empty `cost_kind` is a model call, and that is a fact about history rather than a
default.** Every row written before this column existed was a model call — it was the only
shape the ledger could represent — and Tinybird backfills a new String column with the
empty string on the rows that predate it. So the predicate has to accept both, and stating
it once here is what keeps the three aggregates from disagreeing about what history was.

Not a parameter: a caller that could pass its own predicate is a caller that can
accidentally reconcile Postgres against a population Postgres does not hold.
"""


@dataclass(frozen=True, slots=True)
class TokenMeasure:
    """What a model call consumed (§9.3's `usage` block).

    `input_tokens` is the **uncached remainder**: providers report cached input separately
    and adding the two would bill the cached portion twice (`ModelPrice.cost_usd`).
    """

    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    @property
    def kind(self) -> CostKind:
        return CostKind.MODEL_CALL


@dataclass(frozen=True, slots=True)
class VendorMeasure:
    """What a vendor call consumed — a count of the vendor's own billing unit.

    The unit is not a field. It is read from `vendors.unit_for`, so a page can never be
    filed as a request by a call site that passed the wrong constant; see that module for
    why the unit belongs to the vendor rather than to the caller.
    """

    vendor: Vendor
    units: int

    def __post_init__(self) -> None:
        if self.units < 0:
            raise ValueError(
                f"A vendor call cannot consume {self.units} units. A call that was never "
                "made is not recorded at all, which is a different fact from a negative one."
            )

    @property
    def kind(self) -> CostKind:
        return CostKind.VENDOR_CALL

    @property
    def unit(self) -> VendorUnit:
        return unit_for(self.vendor)


@dataclass(frozen=True, slots=True)
class AudioMeasure:
    """What a transcription consumed: whole seconds of audio (§7.6).

    The third shape, because a transcription model bills neither tokens nor a vendor's
    request — the model gateway prices it per second of input audio — and filing it as a model call
    with zero tokens would put a dollar figure beside a measure that explains none of it.
    """

    seconds: int

    def __post_init__(self) -> None:
        if self.seconds < 0:
            raise ValueError("A transcription cannot consume a negative duration.")

    @property
    def kind(self) -> CostKind:
        return CostKind.TRANSCRIPTION


Measure = TokenMeasure | VendorMeasure | AudioMeasure
"""The three cost shapes §25.2 records.

A union rather than one class with two sets of optional fields, because `mypy --strict`
can then refuse a vendor call carrying token counts at the point it is written rather than
at the point somebody reads the aggregate — by which time the row is already in an
append-only store and cannot be corrected. A third shape, if a vendor ever bills in one,
is a third member here and a third `case` in `as_row`; nothing else moves.
"""


@dataclass(frozen=True, slots=True)
class CostEvent:
    """One billed call, as §25.2 requires it recorded.

    **The grain is a billed call, not a model call.** §25.2 was written when the two were
    the same thing; they stopped being the same the moment Eulen paid a vendor that bills
    per page. The envelope below — when, what for, which activity, which student, which
    reservation, what it cost — is identical for both, and `measure` carries the part that
    is not.

    Deliberately built from primitives rather than from the metering types. `analytics`
    and `accounts` are both functional areas, and `accounts` already imports this
    package's outbox — so a type flowing the other way would make the two mutually
    dependent for the sake of a serialization detail. `measure` is the one exception and
    it points the permitted way: `Vendor` lives in this package, so `accounts` importing
    it is the dependency that already exists rather than a new one.
    """

    occurred_at: datetime
    purpose: str
    """Generation or ledger-only compute purpose, as its wire value. The column every
    item in §18.9's register is summed by."""

    measure: Measure
    """What was consumed, and implicitly which of the two shapes this row is."""

    real_cost_usd: Decimal | None
    """What this call really cost, or `None` where it could not be priced.

    **`None` is not zero, and the difference is the whole reason this field is nullable.**
    A vendor whose unit price is not configured produces a row that records *how many*
    units were consumed and declines to say what they cost; a vendor on a free tier —
    Azure's F0 allows 500 pages a month and bills nothing — produces a measured
    `Decimal(0)`. Collapsing the two would reintroduce the exact defect this shape exists
    to remove: a cost that was never recorded, displayed as a cost that was zero.

    A model call is always priced, because the application refuses to run a model the
    catalog cannot price, and `__post_init__` holds it to that.
    """

    user_id: str | None = None
    """The student this call is attributed to, or null for a platform-borne call
    (§18.9)."""

    reservation_id: str | None = None
    """The turn this call settles against (§18.6). Null exactly when `user_id` is."""

    action: str | None = None
    """The metered action that caused the call, where there was one."""

    thread_depth: int | None = None
    """How deep into its conversation the turn that caused this call sat (§25.3).

    1-based; `None` for a call with no turn behind it. Every call a turn makes carries the
    same value, so a depth aggregate sums the turn's whole cost rather than its generation
    alone -- which matters, because the auxiliary work is 23% of a long conversation's cost
    and settles on a different path from the answer.
    """

    language: str | None = None
    """The student's interface language, for §22.1.1's cost dimension."""

    passage_count: int | None = None
    """Retrieved passages in region B on this turn; `0` ungrounded, `None` where no turn."""

    turn_reasoning_level: str | None = None
    """The reasoning level the turn that caused this call answered at (§9.5), shared by every
    call the turn makes; `None` where no turn. One metered action covers every level, so this
    is what a cost-per-level aggregate groups by."""

    reasoning_level: str | None = None
    """The reasoning level this call itself was sent at — the turn's level for its answer,
    the internal level for its router, memory judge and title — or `None` for a call sent
    without one (an embedding, a rerank, a transcription, a vendor)."""

    provider: str | None = None
    """Who served a model call — the provider half of its price key."""

    model: str | None = None
    """The model that actually served a model call, which is what it was priced by."""

    price_version: str | None = None
    """The catalog entry that priced this row (`eulen/accounts/pricing/catalog.lock`), so an
    aggregate can be recomputed exactly and a price change is visible as a change of version."""

    attribution: str | None = None
    """`student` or `platform` on a student's action (§18.9); null where there was none."""

    cause: str | None = None
    """Why Eulen absorbed a `platform` row (`metering.AbsorbedCause`)."""

    estimated: bool = False
    """Whether the measure is a local estimate — a stream stopped before its usage block."""

    post_turn: bool = False
    """Whether this row is work the turn caused after answering, which its retention pays
    for (§11.3): the memory judge, the title, the memory embedding.

    **Carried because no column can stand in for it.** The purpose names the memory judge and
    the title; the embedding shares `embedding` with an upload's chunks, which belong to
    their turn. A reader summing a turn's retention therefore needs this flag, and every row
    that is not post-turn work answers `false` — the identity of a sum over it."""

    activity: Activity = Activity.PRODUCT
    """§32.72's second dimension: which piece of work this spend belongs to.

    Defaulted to `product` rather than required, because that is what every call on the
    request path is and there are far more of those than there will ever be development
    runs. The default is safe in the one direction that matters: a call that forgets to
    say is counted as product cost, which overstates the product and understates
    development — the direction that cannot make a margin look better than it is.
    """

    def __post_init__(self) -> None:
        """Refuse the two rows that would corrupt the register irrecoverably.

        **First, a student-attributed row that claims a development activity** (§32.72).
        This is the acceptance criterion "no student turn can carry any other value",
        implemented rather than documented. A `user_id` means a student's turn caused
        this call; a Group D activity means it was development spend with no student at
        all. A row asserting both is not a row with a wrong label — it is two mutually
        exclusive facts, and it would corrupt §18.9's register in the one way that cannot
        be corrected afterwards, because by the time anyone reads the aggregate the row
        is already in an append-only store.

        **Second, an unpriced model call.** `None` means "this could not be priced", which
        is a true thing to say about an evaluation vendor nobody catalogued and never a true
        thing to say about a model call: every model the application runs is catalogued, so
        a `None` here would be a defect reporting itself as missing configuration.

        Raising here rather than in each recording path is deliberate: this is the one
        place every row passes through, so no future caller can route around it.
        """
        if self.user_id is not None and self.activity is not Activity.PRODUCT:
            raise ActivityMisattributedError(
                f"A cost row attributed to a student cannot carry activity "
                f"{self.activity.value!r}. §18.9 Group D spend has no student, and "
                "§32.72 makes `product` the only value a request-path call may carry."
            )
        if self.real_cost_usd is None and isinstance(self.measure, TokenMeasure):
            raise UnpricedModelCallError(
                "A model call cannot be unpriced: every model the application runs has a "
                "catalogued price, so a null cost here is a defect in a recording path."
            )

    @property
    def cost_kind(self) -> CostKind:
        return self.measure.kind

    def as_row(self) -> dict[str, Any]:
        """The NDJSON row.

        `real_cost_usd` is serialised as a **string**, not a float. These are figures
        like `0.0000287`, and the whole point of the ledger is that they sum to
        something trustworthy across millions of rows — round-tripping them through a
        binary float on the way into an analytics store would introduce exactly the
        drift the sum exists to measure.

        **One flat row shape, whichever path and whichever cost shape produced it**
        (§32.72). Both recording paths and both measures serialise through here, so a
        reader cannot tell which wrote a row and no aggregate has to union two sources.
        The columns a row does not use carry the identity of their sum — zero for a count,
        the empty string for a dimension — rather than null, so `sum()` and `GROUP BY`
        over a mixed population need no `coalesce` and cannot silently drop a row.

        **`unpriced_vendor_units` is derived, never passed.** It is `units` exactly when
        the cost is unknown, which makes every aggregate self-describing: a register line
        showing `$0.00` beside 4,000 unpriced pages cannot be read as four thousand free
        pages, and one showing `$0.00` beside zero unpriced pages is a measured zero.
        """
        row: dict[str, Any] = {
            "occurred_at": self.occurred_at.isoformat(),
            "purpose": self.purpose,
            "activity": self.activity.value,
            "cost_kind": self.cost_kind.value,
            "user_id": self.user_id,
            "reservation_id": self.reservation_id,
            "action": self.action,
            "thread_depth": self.thread_depth,
            "language": self.language,
            "passage_count": self.passage_count,
            "turn_reasoning_level": self.turn_reasoning_level or "",
            "reasoning_level": self.reasoning_level or "",
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "vendor": "",
            "vendor_unit": "",
            "vendor_units": 0,
            "unpriced_vendor_units": 0,
            "real_cost_usd": str(self.real_cost_usd if self.real_cost_usd is not None else 0),
            "provider": self.provider or "",
            "model": self.model or "",
            "price_version": self.price_version or "",
            "attribution": self.attribution or "",
            "cause": self.cause or "",
            "estimated": self.estimated,
            "post_turn": self.post_turn,
            "audio_seconds": 0,
        }
        match self.measure:
            case TokenMeasure() as tokens:
                row["input_tokens"] = tokens.input_tokens
                row["cached_input_tokens"] = tokens.cached_input_tokens
                row["output_tokens"] = tokens.output_tokens
            case VendorMeasure() as vendor:
                row["vendor"] = vendor.vendor.value
                row["vendor_unit"] = vendor.unit.value
                row["vendor_units"] = vendor.units
                row["unpriced_vendor_units"] = vendor.units if self.real_cost_usd is None else 0
            case AudioMeasure() as audio:
                row["audio_seconds"] = audio.seconds
        return row


@dataclass(frozen=True, slots=True)
class DailyTotals:
    """One day's user-attributed totals, as one side of the reconciliation (§25.2).

    Every row a student's action produced — model calls, vendor calls and transcription,
    whoever paid for them — because that is exactly what `ledger_lines` holds on the other
    side, line for line (`eulen.analytics.reconciliation`). Rows with no student (§18.9
    Group A, and every development activity) exist only here and are excluded, or the two
    sides could never agree.
    """

    day: date
    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    real_cost_usd: Decimal


@dataclass(frozen=True, slots=True)
class ActivityTotals:
    """One `activity`'s spend over a window — §18.9's register, as a number (§32.72).

    Carries the same measures the register is stated in. Nothing here is per-user: a
    Group D activity has no student, and the `product` row aggregates every student
    together, so a per-user breakdown would be a different question answered by the
    Postgres ledger.

    **`real_cost_usd` spans every cost shape and the measures beneath it do not.** "How
    much did activity X cost" has one answer in dollars, which is the question §18.9 asks;
    "how many tokens", "how many seconds" and "how many vendor units" are three questions
    about three populations, and a single `calls` count over all of them would be a fourth.
    So the calls are split, the measures are not mixed, and the totals add up in the one
    column where adding them up means something.

    **Transcription is counted, because its dollars are in `real_cost_usd`.** A speech call
    billed by the second is a model-key call — the same population `model_totals` reconciles
    against a provider's invoice — and it was the one shape `calls` left out while the
    dollar column counted its spend. Its measure is `audio_seconds`, on the same rule as a
    vendor call's `vendor_units`.
    """

    activity: Activity
    model_calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    transcription_calls: int
    audio_seconds: int
    vendor_calls: int
    vendor_units: int
    unpriced_vendor_units: int
    """Units consumed by vendor calls whose unit price is not configured (§18.9).

    **The column that stops a zero from lying.** `real_cost_usd` omits exactly this much
    spend, so a register line reporting `$0.00` against a non-zero figure here is saying
    "this was not priced", and one reporting `$0.00` against zero is saying "this was
    free". Before this existed the two were the same number and the first was much more
    often the true one.
    """

    real_cost_usd: Decimal
    """Every priced row's dollars, all shapes together. Understated by whatever
    `unpriced_vendor_units` counts, and never silently: see that field."""

    @property
    def calls(self) -> int:
        """Billed calls of every shape.

        A property rather than a stored column, so it cannot drift from its parts.
        """
        return self.model_calls + self.transcription_calls + self.vendor_calls

    @property
    def fully_priced(self) -> bool:
        """Whether `real_cost_usd` accounts for everything this activity consumed."""
        return self.unpriced_vendor_units == 0


@dataclass(frozen=True, slots=True)
class UnclassifiedTotals:
    """Spend the stream holds under an `activity` this build cannot name (§18.9, §32.72).

    **The rows the register used to drop.** `activity` reached the datasource after the
    stream had already been recording, and Tinybird backfills a new String column with the
    empty string — the same shape `model_totals` reports as an empty model name. A row
    from a build newer than this one lands here too, because a value nobody here has heard
    of is not a value to coerce. So `activity` is the raw string: `""` says the row
    predates the dimension, and any other value names a member this deployment lacks.

    **Reported rather than skipped, because the dollars are real.** They are on the
    provider's key like every other call's, and a register that omitted them disagreed
    with `daily_totals` over the same window while every line of it still looked right.
    Folding them into a named activity would be worse: that is somebody else's spend
    appearing in that activity's column, which is the one error the closed enum exists to
    prevent.

    **The measures a register line cannot be read without, and no more.** Nobody can
    attribute this spend, so a token and vendor-unit breakdown would be detail about a
    population with no name; what reconciles the register's total is the dollars, the
    calls behind them, and whether any of those units went unpriced.
    """

    activity: str
    calls: int
    real_cost_usd: Decimal
    unpriced_vendor_units: int


@dataclass(frozen=True, slots=True)
class ActivityRegister:
    """§18.9's register over a window: what it can name, and what it cannot (§32.72).

    **Two tuples rather than one, so the split is in the type.** A single tuple would let a
    caller build `{row.activity: row}` — the shape the register's own report is assembled
    with — and key an unnamed row under a string no `Activity` member equals, which is how
    somebody's spend gets misattributed by whoever reads it next. `unclassified` is
    reported beside the register's lines and is never merged into one.
    """

    classified: tuple[ActivityTotals, ...]
    unclassified: tuple[UnclassifiedTotals, ...]


@dataclass(frozen=True, slots=True)
class VendorTotals:
    """One `(activity, vendor)` pair's consumption over a window (§18.9 Groups C, D, F).

    **The decomposition `ActivityTotals` deliberately does not carry.** A register line
    saying an activity spent $4,120 is the answer to §18.9's question; "on what" is the
    next question anybody asks, and for a vendor-billed activity it is the one that makes
    the figure checkable — 412,000 pages at $10 per thousand is an arithmetic claim a
    reader can verify against a published price, where a bare dollar total is not.

    `unit` travels with the row rather than being looked up, because it is what the count
    means and a reader of a stored aggregate should not need this module to interpret one.
    """

    activity: Activity
    vendor: Vendor
    unit: VendorUnit
    calls: int
    units: int
    unpriced_units: int
    real_cost_usd: Decimal


@dataclass(frozen=True, slots=True)
class ModelTotals:
    """What one served model consumed over a window, across every activity — the figure a
    provider's invoice is checked against (`tools.reconcile_invoice`).

    Every row on the provider's key: product and development alike, student and platform,
    because the invoice covers all of them. Transcription is counted in seconds beside the
    tokens, and priced into the same dollar total.
    """

    provider: str
    model: str
    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    audio_seconds: int
    real_cost_usd: Decimal


@dataclass(frozen=True, slots=True)
class AuxiliaryShare:
    """What the work around real turns cost, beside the turns' own answers (§9.4, §11.3).

    **Three buckets, because the product draws two distinctions and the report has to keep
    both.** A turn's cost is its answer, the auxiliary calls §9.4 rule 2 enumerates
    (routing, remembering, compacting, titling, suggesting a skill), and the post-turn work
    those purposes cannot name — the memory embeddings, charged to the turn's retention
    (§11.3). The first distinction is a purpose taxonomy; the second is the `post_turn` flag,
    because an embedding carries `embedding`, a ComputePurpose that never creates a
    generation row. Folding the embeddings into `auxiliary_cost_usd` would report them under
    a name the architecture does not give them; leaving them out would report them as the
    answer. So they are counted apart, and a consumer that wants "the work around the
    answer" adds the two — no row is in more than one bucket.

    Every auxiliary and post-turn call is charged to its turn exactly, like the answer
    (§18.3), so none of this is a coefficient's input: it is the monitored share of a turn's
    cost the student did not ask for.
    """

    turns: int
    """Distinct turn reservations seen in the window — the denominator."""

    auxiliary_calls: int
    """How many auxiliary calls those turns caused. Reported beside the cost because a
    coefficient that moved because the *number* of auxiliary calls changed is a different
    finding from one that moved because each got more expensive."""

    post_turn_calls: int
    """How many post-turn calls those turns caused that no auxiliary purpose names."""

    auxiliary_cost_usd: Decimal
    post_turn_cost_usd: Decimal
    """The memory embeddings: post-turn work outside `AUXILIARY_PURPOSES` (§11.3)."""

    primary_cost_usd: Decimal
    """Everything that was neither — the turns' own generations. Carried so the overhead can
    be read as a ratio as well as an absolute, which is the form §18.3's "effective messages
    per window" question is actually asked in."""


@dataclass(frozen=True, slots=True)
class DepthBand:
    """What turns at one conversation depth cost (§25.3, §18.3).

    One row per depth, which is what makes both questions answerable from the same
    aggregate: the **cost** question reads `cost_usd / turns`, and the **distribution**
    question reads `turns` as a survival curve -- the turns recorded at depth k are
    exactly the conversations that reached depth k, so `turns[k] / turns[1]` is the
    fraction of conversations that got at least that far.

    That second reading is the reason depth is stored as an ordinal and not a thread id
    (`accounts/ledger.TurnDimensions`): the distribution falls out without anything in the
    analytics store being able to reassemble a student's conversation.
    """

    depth: int
    turns: int
    """Distinct reservations at this depth -- conversations that reached it."""

    calls: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_usd: Decimal

    @property
    def cost_per_turn_usd(self) -> Decimal:
        return self.cost_usd / self.turns if self.turns else Decimal(0)

    @property
    def cached_share(self) -> float:
        """How much of this depth's input the prefix cache served.

        The measure §8.2's region-B placement is judged by: a grounded turn invalidates
        everything after region B, and this is where that shows up as money.
        """
        total = self.input_tokens + self.cached_input_tokens
        return self.cached_input_tokens / total if total else 0.0


class CostLedgerStream:
    """The Tinybird half of §25.2's ledger.

    Configuration is checked at construction and never again per call, so an
    unconfigured deployment costs one boolean on the hot path rather than a repeated
    lookup — and so `is_configured` can answer honestly without a round trip, which is
    the distinction §32.44 keeps between "not configured" and "configured but failing".
    """

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        api_url: str | None,
        token: str | None,
        datasource: str,
    ) -> None:
        self._client = client
        self._api_url = api_url.rstrip("/") if api_url else None
        self._token = token
        self._datasource = datasource
        self._lost_events = 0

    @property
    def is_configured(self) -> bool:
        """Whether both the endpoint and the token were supplied. No I/O."""
        return self._api_url is not None and self._token is not None

    @property
    def lost_events(self) -> int:
        """Rows this stream has failed to append since it was built.

        Nothing in a student's turn reads this — an append never fails one (§25.2, `record`).
        It exists for a harness that measures a run by reading this stream: a row that never
        arrived is a call the measurement did not see, and a calibration derived from a
        partial stream is a hold sized below what the traffic costs.
        """
        return self._lost_events

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def record(self, *events: CostEvent) -> bool:
        """Append cost events. Returns whether they were sent.

        **Never raises.** An analytics append is not allowed to fail a student's turn:
        §25.2 exists to measure the cost of work, not to gate it. A failure is logged
        without the payload — the rows carry a `user_id` and §25.1 redacts at the
        logging boundary rather than at call sites — and the nightly reconciliation is
        what turns a persistent failure into a visible discrepancy rather than a silent
        one.
        """
        if not events:
            return False
        if not self.is_configured:
            return False

        body = "\n".join(json.dumps(event.as_row(), separators=(",", ":")) for event in events)
        try:
            response = await self._client.post(
                f"{self._api_url}{EVENTS_PATH}",
                params={"name": self._datasource},
                content=body.encode("utf-8"),
                headers=self._headers(),
                timeout=INGEST_TIMEOUT,
            )
            response.raise_for_status()
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            self._lost_events += len(events)
            logger.warning(
                "Cost-ledger append failed",
                extra={"analytics_error": type(error).__name__, "event_count": len(events)},
            )
            return False
        return True

    async def daily_totals(self, day: date) -> DailyTotals | None:
        """The stream's own totals for one day, for reconciliation (§25.2).

        Restricted to **user-attributed rows**, because rows with no student exist only in
        this stream; every row a student's action produced is also a `ledger_lines` row, so
        the two sides are the same population and must agree exactly.

        Returns `None` when Tinybird is not configured or does not answer, which the
        caller reports as an unreconciled day rather than as a reconciled one.
        """
        if not self.is_configured:
            return None

        query = (
            "SELECT count() AS calls, "
            "sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) = toDate('{day.isoformat()}') "
            "AND user_id IS NOT NULL "
            "FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None
        if not rows:
            return DailyTotals(
                day=day,
                calls=0,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                real_cost_usd=Decimal(0),
            )
        row = rows[0]
        return DailyTotals(
            day=day,
            calls=int(row.get("calls") or 0),
            input_tokens=int(row.get("input_tokens") or 0),
            cached_input_tokens=int(row.get("cached_input_tokens") or 0),
            output_tokens=int(row.get("output_tokens") or 0),
            real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
        )

    async def activity_totals(self, *, since: date, until: date) -> ActivityRegister | None:
        """§18.9's register over a window, one row per `activity` (§32.72).

        **This is what turns the register from an inventory into a number.** Every Group D
        activity is summable on its own and against the others, and `product` sits beside
        them on the same stream — so "what did the product cost" and "what did developing
        it cost" are one `GROUP BY` apart, which is the specific property §32.72 ruled out
        a per-activity datasource in order to keep.

        `until` is inclusive, because the caller thinks in whole days and a half-open
        upper bound on a date is the kind of off-by-one nobody notices in an aggregate.

        **`None` when the sink is unconfigured or does not answer, an empty register when it
        answered and the window held no rows.** The two are not the same fact — "nothing was
        spent" is a measurement, "nothing could be read" is not — and answering both with
        nothing let the register print a total of zero and `fully_priced: true` for a stream
        it had failed to read. Same rule `daily_totals` already states for the same reason.

        **Every row is in one of the register's two tuples, and the total is the sum of
        both.** A row whose `activity` this build cannot name used to be dropped, which
        understated the window by exactly that much without saying so; it is now reported as
        unclassified instead. See `UnclassifiedTotals` for why neither skipping nor folding
        it into a known activity is an option.

        **Every cost shape, counted apart and summed together.** The dollar column spans
        every row because that is the question; the token, second and unit columns are
        computed with `sumIf`/`countIf` over each shape's own rows, so a vendor call
        contributes no tokens and a model call contributes no units. A plain
        `sum(input_tokens)` over a mixed population would still be right — a vendor row
        carries zero — but stating the restriction makes the row's meaning independent of
        that coincidence, and it is what keeps `model_calls` from counting page reads.
        """
        if not self.is_configured:
            return None

        query = (
            f"SELECT activity, countIf({MODEL_CALL_ROWS}) AS model_calls, "
            f"sumIf(input_tokens, {MODEL_CALL_ROWS}) AS input_tokens, "
            f"sumIf(cached_input_tokens, {MODEL_CALL_ROWS}) AS cached_input_tokens, "
            f"sumIf(output_tokens, {MODEL_CALL_ROWS}) AS output_tokens, "
            f"countIf(cost_kind = '{CostKind.TRANSCRIPTION.value}') AS transcription_calls, "
            f"sumIf(audio_seconds, cost_kind = '{CostKind.TRANSCRIPTION.value}') AS audio_seconds, "
            f"countIf(cost_kind = '{CostKind.VENDOR_CALL.value}') AS vendor_calls, "
            "sum(vendor_units) AS vendor_units, "
            "sum(unpriced_vendor_units) AS unpriced_vendor_units, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "GROUP BY activity ORDER BY activity FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None

        totals: list[ActivityTotals] = []
        unclassified: list[UnclassifiedTotals] = []
        for row in rows:
            name = str(row.get("activity") or "")
            if name not in set(Activity):
                # Two populations, and neither is a value to coerce into `product`: folding
                # either in would silently misattribute somebody else's spend, and skipping
                # it left these dollars out of a total that read as complete.
                if name:
                    logger.warning("Unrecognised cost activity", extra={"activity": name})
                unclassified.append(
                    UnclassifiedTotals(
                        activity=name,
                        # The same definition `ActivityTotals.calls` uses: billed calls of
                        # every shape together.
                        calls=(
                            int(row.get("model_calls") or 0)
                            + int(row.get("transcription_calls") or 0)
                            + int(row.get("vendor_calls") or 0)
                        ),
                        real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
                        unpriced_vendor_units=int(row.get("unpriced_vendor_units") or 0),
                    )
                )
                continue
            totals.append(
                ActivityTotals(
                    activity=Activity(name),
                    model_calls=int(row.get("model_calls") or 0),
                    input_tokens=int(row.get("input_tokens") or 0),
                    cached_input_tokens=int(row.get("cached_input_tokens") or 0),
                    output_tokens=int(row.get("output_tokens") or 0),
                    transcription_calls=int(row.get("transcription_calls") or 0),
                    audio_seconds=int(row.get("audio_seconds") or 0),
                    vendor_calls=int(row.get("vendor_calls") or 0),
                    vendor_units=int(row.get("vendor_units") or 0),
                    unpriced_vendor_units=int(row.get("unpriced_vendor_units") or 0),
                    real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
                )
            )
        return ActivityRegister(classified=tuple(totals), unclassified=tuple(unclassified))

    async def vendor_totals(self, *, since: date, until: date) -> tuple[VendorTotals, ...] | None:
        """What each activity consumed from each vendor over a window (§18.9 Groups C, F).

        **The breakdown that makes a vendor-billed figure checkable.** `activity_totals`
        answers §18.9's question in dollars; this answers "on what", in the vendor's own
        billing unit, so a total can be verified against a published price instead of
        trusted. It is also where an unpriced vendor becomes nameable rather than merely
        countable: the activity row says spend is missing, this row says whose.

        Restricted to vendor rows. A model call has no vendor, and grouping it under the
        empty string would invent a seventh vendor named nothing.

        `None` for an unconfigured or unreachable sink and `()` for one that answered with
        no vendor rows, on the same rule `activity_totals` states: the register reads this
        to decide `fully_priced`, and an empty tuple for a failed read would let it call an
        unreadable window fully priced.
        """
        if not self.is_configured:
            return None

        query = (
            "SELECT activity, vendor, vendor_unit, count() AS calls, "
            "sum(vendor_units) AS units, "
            "sum(unpriced_vendor_units) AS unpriced_units, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            f"AND cost_kind = '{CostKind.VENDOR_CALL.value}' "
            "GROUP BY activity, vendor, vendor_unit "
            "ORDER BY activity, vendor FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None

        totals: list[VendorTotals] = []
        for row in rows:
            activity = str(row.get("activity") or "")
            vendor = str(row.get("vendor") or "")
            unit = str(row.get("vendor_unit") or "")
            if (
                activity not in set(Activity)
                or vendor not in set(Vendor)
                or unit not in set(VendorUnit)
            ):
                # Same rule as `activity_totals`: a value this build does not know belongs
                # to a newer one, and coercing it would attribute somebody else's spend.
                logger.warning(
                    "Unrecognised vendor cost row skipped",
                    extra={"activity": activity, "cost_vendor": vendor, "cost_unit": unit},
                )
                continue
            totals.append(
                VendorTotals(
                    activity=Activity(activity),
                    vendor=Vendor(vendor),
                    unit=VendorUnit(unit),
                    calls=int(row.get("calls") or 0),
                    units=int(row.get("units") or 0),
                    unpriced_units=int(row.get("unpriced_units") or 0),
                    real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
                )
            )
        return tuple(totals)

    async def model_totals(self, *, since: date, until: date) -> tuple[ModelTotals, ...] | None:
        """Each served model's consumption and catalogued cost over a window.

        Rows written before the stream carried a model have none and are grouped under an
        empty name rather than dropped, so the invoice comparison shows how much of the
        window predates the dimension.

        `None` where the stream cannot be read, `()` where it answered and held no rows: the
        invoice comparison would otherwise state that a readable window recorded nothing,
        which is a divergence rather than a missing measurement.
        """
        if not self.is_configured:
            return None
        query = (
            "SELECT provider, model, count() AS calls, "
            "sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(audio_seconds) AS audio_seconds, "
            "sum(toDecimal128(real_cost_usd, 10)) AS real_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            f"AND ({MODEL_CALL_ROWS} OR cost_kind = '{CostKind.TRANSCRIPTION.value}') "
            "GROUP BY provider, model ORDER BY provider, model FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None
        return tuple(
            ModelTotals(
                provider=str(row.get("provider") or ""),
                model=str(row.get("model") or ""),
                calls=int(row.get("calls") or 0),
                input_tokens=int(row.get("input_tokens") or 0),
                cached_input_tokens=int(row.get("cached_input_tokens") or 0),
                output_tokens=int(row.get("output_tokens") or 0),
                audio_seconds=int(row.get("audio_seconds") or 0),
                real_cost_usd=Decimal(str(row.get("real_cost_usd") or "0")),
            )
            for row in rows
        )

    async def auxiliary_share(
        self,
        *,
        since: date,
        until: date,
        auxiliary_purposes: frozenset[str],
        turn_actions: frozenset[str],
    ) -> AuxiliaryShare | None:
        """A turn's cost split into its answer, its auxiliary calls and its post-turn work
        (§9.4, §11.3, §18.6).

        Every auxiliary and post-turn call carries the **triggering turn's**
        `reservation_id` (§18.6), so grouping the stream over a set of reservations separates
        what a turn's own answer cost from what the work around it cost.

        **A turn is a message, not every reservation in the window.** `turns` counts
        reservations whose `action` is one the caller names as a turn, because the work this
        share measures is the post-turn retention only a message's turn is given (§11.3) — a
        memory-panel embedding or a library indexing run opens a reservation of its own, and is
        neither a turn nor the overhead of one. Counting them would make the share fall as
        traffic unrelated to conversations grew. Post-turn rows carry their turn's action
        (`_stream_lines(written, entry.action, …)`), so the judge, the title and both
        embeddings stay on the turn they belong to.

        **Three buckets, from one expression, so no row is counted twice.** `auxiliary` is a
        purpose taxonomy — the five purposes §9.4 rule 2 enumerates — and no embedding carries
        one: an embedding is `embedding`, a ComputePurpose. So a row is auxiliary by purpose
        first; what is left is post-turn work (the memory embeddings §11.3 says the retention
        pays for) or the answer itself. The bucket is written once and interpolated into every
        aggregate, which is what keeps the three sums a partition rather than three
        independent guesses at one.

        Rows written before `post_turn` existed read as false, so a window spanning that
        deploy counts their embeddings as primary: a classification that was never recorded
        cannot be recovered here.

        **`post_turn` has to be a boolean or numeric column**, receiving the row's JSON
        `true`/`false` — the shape `estimated` already has. Declared as `String` the predicate
        is a type mismatch and the query fails; that returns `None` below, so the report says
        it could not measure. Nothing here degrades into a measured zero.

        Restricted to **student-attributed** model calls. A call Eulen absorbed is not part of
        what the student paid, a call with no triggering turn has no turn to be an overhead
        *of*, and a vendor call a turn caused is a different measure from the model work this
        share describes. Rows written before `attribution` existed backfill empty, which is
        neither `platform` nor a claim about who paid, and are kept — the same reading
        `MODEL_CALL_ROWS` gives its own history.

        Returns `None` when Tinybird is not configured or does not answer — an unmeasured
        share, not a measured zero.
        """
        if not self.is_configured:
            return None

        if not turn_actions:
            # An overhead share is over turns; without them the query would name no action,
            # and a figure that measured something else would still be labelled `turns`.
            raise ValueError("An auxiliary share is over turns; no turn actions were given.")

        turns = ", ".join(f"'{action}'" for action in sorted(turn_actions))
        if auxiliary_purposes:
            auxiliary = ", ".join(f"'{purpose}'" for purpose in sorted(auxiliary_purposes))
            bucket = f"multiIf(purpose IN ({auxiliary}), 1, coalesce(post_turn, 0) = 1, 2, 3)"
        else:
            bucket = "multiIf(coalesce(post_turn, 0) = 1, 2, 3)"
        query = (
            "SELECT countDistinct(reservation_id) AS turns, "
            f"sumIf(toDecimal128(real_cost_usd, 10), {bucket} = 1) AS auxiliary_cost_usd, "
            f"countIf({bucket} = 1) AS auxiliary_calls, "
            f"sumIf(toDecimal128(real_cost_usd, 10), {bucket} = 2) AS post_turn_cost_usd, "
            f"countIf({bucket} = 2) AS post_turn_calls, "
            f"sumIf(toDecimal128(real_cost_usd, 10), {bucket} = 3) AS primary_cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "AND user_id IS NOT NULL AND reservation_id IS NOT NULL "
            f"AND action IN ({turns}) "
            "AND attribution != 'platform' "
            f"AND {MODEL_CALL_ROWS} "
            "FORMAT JSON"
        )
        rows = await self._rows(query)
        if rows is None:
            return None
        row = rows[0] if rows else {}
        return AuxiliaryShare(
            turns=int(row.get("turns") or 0),
            auxiliary_calls=int(row.get("auxiliary_calls") or 0),
            post_turn_calls=int(row.get("post_turn_calls") or 0),
            auxiliary_cost_usd=Decimal(str(row.get("auxiliary_cost_usd") or "0")),
            post_turn_cost_usd=Decimal(str(row.get("post_turn_cost_usd") or "0")),
            primary_cost_usd=Decimal(str(row.get("primary_cost_usd") or "0")),
        )

    async def depth_bands(
        self, *, since: date, until: date, language: str | None = None
    ) -> tuple[DepthBand, ...]:
        """Cost and volume per conversation depth (§25.3).

        **How a turn's cost grows with its conversation.** A turn re-transmits its history,
        so what it costs at depth 40 is not what it costs at depth 1 — and since every turn
        is charged exactly, the student pays the difference. This is the query that says by
        how much, and how often it happens.

        Every call a turn made carries the turn's depth, including the auxiliary work that
        settles after it (§11.3), so a band sums a turn's whole cost rather than its
        generation alone. That matters at depth: auxiliary is a fifth of a long
        conversation's cost and reaches this stream by a different path from the answer.

        Returns an empty tuple when Tinybird is not configured or does not answer -- an
        unmeasured distribution, never an empty one presented as measured.
        """
        if not self.is_configured:
            return ()

        from eulen.accounts.models import Language

        # The value is interpolated into the SQL the Query API runs, so it is held to the
        # product's two languages first: a caller passing a string through could otherwise
        # write the rest of the query.
        if language is not None and language not in {member.value for member in Language}:
            raise ValueError(f"{language!r} is not a product language.")
        clause = f"AND language = '{language}' " if language is not None else ""
        query = (
            "SELECT thread_depth AS depth, countDistinct(reservation_id) AS turns, "
            "count() AS calls, sum(input_tokens) AS input_tokens, "
            "sum(cached_input_tokens) AS cached_input_tokens, "
            "sum(output_tokens) AS output_tokens, "
            "sum(toDecimal128(real_cost_usd, 10)) AS cost_usd "
            f"FROM {self._datasource} "
            f"WHERE toDate(occurred_at) >= toDate('{since.isoformat()}') "
            f"AND toDate(occurred_at) <= toDate('{until.isoformat()}') "
            "AND user_id IS NOT NULL AND thread_depth IS NOT NULL "
            f"{clause}"
            "GROUP BY depth ORDER BY depth FORMAT JSON"
        )
        rows = await self._rows(query)
        if not rows:
            return ()
        return tuple(
            DepthBand(
                depth=int(row["depth"]),
                turns=int(row.get("turns") or 0),
                calls=int(row.get("calls") or 0),
                input_tokens=int(row.get("input_tokens") or 0),
                cached_input_tokens=int(row.get("cached_input_tokens") or 0),
                output_tokens=int(row.get("output_tokens") or 0),
                cost_usd=Decimal(str(row.get("cost_usd") or "0")),
            )
            for row in rows
        )

    async def _rows(self, query: str) -> list[dict[str, Any]] | None:
        """Run one aggregate and return its rows, or `None` where it could not be run.

        Shared by the three read paths above rather than repeated in each, because the
        failure posture is the same in all three and is the part that is easy to get
        subtly different: a query that could not run must be distinguishable from one
        that ran and found nothing (§32.44), and a read that raised would turn a missing
        measurement into a failed job.
        """
        try:
            response = await self._client.get(
                f"{self._api_url}{QUERY_PATH}",
                params={"q": query},
                headers=self._headers(),
                timeout=QUERY_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
            logger.warning(
                "Cost-ledger aggregate failed",
                extra={"analytics_error": type(error).__name__},
            )
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def build_cost_ledger_stream(settings: AppSettings, http: httpx2.AsyncClient) -> CostLedgerStream:
    """§25.2's Tinybird sink. Unconfigured is a skipped sink, never a failed request."""
    return CostLedgerStream(
        http,
        api_url=settings.analytics_api_url,
        token=settings.analytics_token,
        datasource=settings.analytics_cost_ledger_datasource,
    )
