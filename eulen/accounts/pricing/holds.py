"""What an action holds before it starts (§18.5).

**A hold is a prediction, and it is refunded.** Settlement charges what the action actually
cost; the hold only decides whether it may start. So a hold is sized to cover almost every
action — the 95th percentile of the measured cost of a whole turn, at *current* catalog
prices — and not the worst one: an action that costs more than its hold is debited the
difference (`eulen.accounts.ledger.settle`), and `metering_max_concurrent_actions` bounds how
far that can take a balance.

**Calibration stores tokens, never dollars.** A calibration record is the per-turn token
triple of every measured turn, for one model (`calibration/<provider>/<tier>/<model>.json`,
written by `tools.economics_calibration derive`). Holds are priced from it at the instant
they are taken, so a price change moves every hold with no re-measurement — and a *model*
change, whose token behaviour is genuinely different, needs a new record.

**A model with no calibration is not refused; it is held conservatively.** Pricing is what
the product cannot run without (`eulen.accounts.pricing.readiness`); a calibration only makes holds
tighter. Without one, a turn holds the sum of every call it can make at its hard bound
(`eulen.accounts.pricing.bounds`) — larger, refunded all the same, and correct from the first turn.
Larger is a long way larger: tens of times a calibrated hold, enough to keep a student with a
small balance from starting a turn they could afford. The process therefore says so when it
starts beside such a model (`eulen.accounts.credits`), because nothing else would: a hold at its
hard bound never overruns, so §25.3's overrun rate cannot notice it.

**A record belongs to a configuration, not only to a model.** What a turn costs is decided by
more than the model's name: the context budget, the output bounds, the ladder, the retrieval
models and the modules that author or size what is sent. A record therefore carries the
`inputs` it was measured under — `serving_configuration`'s settings and a digest of every
declared model-visible module — and a change to any of them makes the record a description of
a turn the product no longer sends. Three things read that:

- `tools.economics_calibration measure` records the inputs it ran under, and `derive` copies
  them into the record, so the evidence names its own configuration (`revision` in `measure.json`).
- `tests/eulen/accounts/pricing` and `tests/tools/test_economics_calibration.py` fail when the
  committed record's inputs no longer match this product — the enforcement §25.2 asks for,
  since `derive --check` alone cannot see a change that leaves the evidence self-consistent.
- `CreditService` compares the running deployment's configuration to the record's at startup and
  logs the difference (`divergences`), which is how a deployed environment that is not the one
  the holds were measured on says so rather than being assumed correct.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, Final

from config.base import AppSettings
from eulen.accounts.models import ReasoningTemperature
from eulen.accounts.pricing.bounds import call_bound_usd, output_cap
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice
from eulen.accounts.pricing.units import charge_credits, hold_credits
from eulen.accounts.reasoning import INTERNAL_EFFORT, WIRE_EFFORT

CALIBRATION_DIRECTORY: Final = Path(__file__).with_name("calibration")

CALIBRATION_SCHEMA: Final = 1
"""The record's format.

`inputs` — the configuration and modules a record was measured under — was added without
changing this number, because the addition is backward-compatible *in the reading direction
only*: a record without them still loads and is treated as one whose configuration is
unknown (`inputs` is then empty), so a deployment meets it as a report rather than a crash
and the harness that produces the next record is not blocked by the one it replaces. Writing
one without them is what is refused, by the tool (`tools.economics_calibration`) and by the
pricing suite — see `tests/tools/test_economics_calibration.py`, which fails until a record
carrying them is committed. The schema number guards against a change that could be *misread*,
and this is not one.
"""

COST_SETTINGS: Final[tuple[str, ...]] = (
    "context_budget_tokens",
    "inference_max_output_tokens_low",
    "inference_max_output_tokens_medium",
    "inference_max_output_tokens_high",
    "inference_max_output_tokens_max",
    "inference_max_output_tokens_router",
    "inference_attachment_byte_budget",
    "retrieval_top_k",
    "ingestion_chunk_characters",
    "ingestion_chunk_overlap_characters",
    "embedding_model",
    "visual_embedding_model",
    "retrieval_reranker_model",
)
"""The settings, besides the served model, that decide how many tokens a chat turn sends.

**The criterion, so that adding one is a decision rather than a guess:** a setting belongs
here when changing it can change the bytes a turn puts in front of the model, or the bound on
what it writes back. `retrieval_top_k` decides how many passages arrive; the chunk sizes
decide how large each is; `inference_attachment_byte_budget` how much of an upload; the
context budget and the output caps how far a turn may go. What is *deliberately absent* is the
rest of the surface — credentials, endpoints, rate limits, queue depths, the calibration of
actions whose hold is a hard bound rather than a measurement (`deep_research_*`, `skill_*`) —
because a change to those cannot move a measured turn's token shape, and a fingerprint that
fired on them would be turned off.

`divergences` and the pricing suite both read this list; the latter asserts every name still
exists on `AppSettings`, so a rename fails the build instead of quietly dropping a field out
of the comparison.
"""

HOLD_QUANTILE: Final = Decimal("0.95")
"""The share of measured turns a hold covers without an overrun."""

TURN_AUXILIARY_CALLS: Final = 3
"""The internal-rung calls one turn can make besides its answer when no calibration says
otherwise: the router before it, the memory judge and the title after it (§11.3, §9.5).
Compaction runs at the student's dial and is bounded with the answer."""

POST_TURN_CALLS: Final = 4
"""The calls a turn's retention covers (§11.3): the memory judge, the title, the message
embedding the judge compares against, and the embedding of the fact it remembers.

**Four, because the retention pays for the memory embeddings too.** The architecture's
attribution rule says so twice — the message the judge compares is embedded and "charged to
the turn's retention", and memory operations including "embedding on write" run "through the
turn's retention" — while the sentence sizing this bound named only the judge and the title.
Bounding two calls left the other two to be debited the moment they landed, which is the one
direction that costs the student rather than Eulen.

**Bounded at the turn's own rate, which is generous on purpose.** An embedding consumes a
message's tokens, not a context budget's, so a chat-model bound overstates each of the two by
a wide margin. That is the safe direction and it is self-correcting: a bound is what this is
for — the accurate figure comes from a calibration record, whose measured post-turn cost
includes the embeddings — and `close_retentions` returns whatever the work did not use
(`auxiliary_retention_seconds`)."""


class CalibrationError(ValueError):
    """A calibration record is malformed. Raised at load, never at a student's turn."""


@dataclass(frozen=True, slots=True)
class TokenShape:
    """One measured unit of work: uncached input, cached input, output."""

    input_tokens: int
    cached_input_tokens: int
    output_tokens: int

    def cost_usd(self, price: ModelPrice) -> Decimal:
        return price.cost_usd(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_input_tokens,
            output_tokens=self.output_tokens,
        )


@dataclass(frozen=True, slots=True)
class Calibration:
    """One model's measured turns, as token shapes (§18.5)."""

    key: ModelKey
    measured_on: str
    evidence: str
    inputs: Mapping[str, object]
    """The configuration and modules the evidence was measured under.

    `configuration` is `serving_configuration`'s output — the settings that decide a turn's
    tokens — and `modules` the digest of every declared model-visible module. Read by
    `divergences` against a running deployment, and by the suite against this product.
    """

    turns: Mapping[ReasoningTemperature, tuple[TokenShape, ...]]
    """Every call a turn made — answer, router, memory judge, title, memory embeddings —
    summed per turn."""

    post_turn: tuple[TokenShape, ...]
    """The work each turn's retention pays for — the memory judge, the title and the memory
    embeddings — summed per turn.

    Read from each call's `post_turn` row (`CostEvent.post_turn`) rather than from its
    purpose: the memory embedding shares a purpose with an upload's chunks, which belong to
    the turn that uploaded them."""


def calibration_path(key: ModelKey) -> Path:
    """Where `key`'s record lives. A model id's `/` becomes `--`, which no id contains."""
    return (
        CALIBRATION_DIRECTORY
        / key.provider
        / key.service_tier
        / f"{key.model.replace('/', '--')}.json"
    )


def committed_records() -> tuple[Path, ...]:
    """Every calibration record the product ships, in a fixed order."""
    return tuple(sorted(CALIBRATION_DIRECTORY.rglob("*.json")))


def _shapes(raw: object, where: str) -> tuple[TokenShape, ...]:
    if not isinstance(raw, list) or not raw:
        raise CalibrationError(f"{where} must be a non-empty list of token triples.")
    shapes: list[TokenShape] = []
    for item in raw:
        if (
            not isinstance(item, list)
            or len(item) != 3
            or not all(isinstance(value, int) and value >= 0 for value in item)
        ):
            raise CalibrationError(f"{where} holds a malformed triple: {item!r}")
        shapes.append(TokenShape(item[0], item[1], item[2]))
    return tuple(shapes)


def parse_calibration(document: Mapping[str, object]) -> Calibration:
    if document.get("schema") != CALIBRATION_SCHEMA:
        raise CalibrationError(f"Calibration schema {document.get('schema')!r} is not supported.")
    provider, model, tier = (
        document.get("provider"),
        document.get("model"),
        document.get("service_tier"),
    )
    if not all(isinstance(value, str) and value for value in (provider, model, tier)):
        raise CalibrationError("A calibration record names its provider, model and tier.")
    turns_raw = document.get("turns")
    if not isinstance(turns_raw, dict):
        raise CalibrationError("A calibration record carries `turns` by dial.")
    turns = {
        dial: _shapes(turns_raw.get(dial.value), f"turns.{dial.value}")
        for dial in ReasoningTemperature
    }
    measured_on, evidence = document.get("measured_on"), document.get("evidence")
    if not isinstance(measured_on, str) or not isinstance(evidence, str):
        raise CalibrationError("A calibration record states when and from what it was measured.")
    inputs = document.get("inputs")
    if inputs is None:
        # A record written before the configuration was recorded. Read as one whose
        # configuration is unknown rather than refused: refusing it would stop the harness
        # that produces the next record from parsing the one it replaces, and `divergences`
        # reports the unknown either way. What it must not do is pass the pricing suite's
        # comparison, which is what makes carrying `inputs` mandatory in practice.
        inputs = {}
    elif not isinstance(inputs, Mapping) or not isinstance(inputs.get("configuration"), Mapping):
        raise CalibrationError(
            "A calibration record's `inputs` state the configuration it was measured under."
        )
    return Calibration(
        key=ModelKey(provider=str(provider), model=str(model), service_tier=str(tier)),
        measured_on=measured_on,
        evidence=evidence,
        inputs=inputs,
        turns=turns,
        post_turn=_shapes(document.get("post_turn"), "post_turn"),
    )


@cache
def calibration_for(key: ModelKey) -> Calibration | None:
    """`key`'s shipped calibration, or `None` where it has none."""
    path = calibration_path(key)
    if not path.exists():
        return None
    calibration = parse_calibration(json.loads(path.read_text(encoding="utf-8")))
    if calibration.key != key:
        raise CalibrationError(f"{path} describes {calibration.key}, not {key}.")
    return calibration


def _ladder() -> tuple[str, Mapping[ReasoningTemperature, str]]:
    """The internal rung's wire effort, and each dial's (§9.5, §32.34).

    Read from `eulen.accounts.reasoning`, the one home of the founder-decided mapping,
    rather than restated here: a second table would be a second place the mapping lives,
    and the day the two disagree is the day a student's setting means something other than
    what the ladder says. The *strings* are what this returns because a calibration record
    fingerprints the wire values.
    """
    return INTERNAL_EFFORT.value, {dial: effort.value for dial, effort in WIRE_EFFORT.items()}


def serving_configuration(settings: AppSettings) -> dict[str, Any]:
    """Everything besides the model's own behaviour that decides a turn's tokens.

    The record stores this, `CreditService` computes it from the running deployment, and the
    suite computes it from the settings the calibration declares — the same function in all
    three, so a comparison between them is a comparison of like with like rather than of a
    record against a hand-built copy of itself.

    Key order is fixed by this function and preserved by `json.dumps`, so two runs of the
    same configuration serialise to the same bytes.
    """
    internal, wire = _ladder()
    return {
        "provider": settings.inference_provider,
        "model": settings.inference_model,
        "service_tier": settings.inference_service_tier,
        "ladder": {"internal": internal, **{dial.value: effort for dial, effort in wire.items()}},
        **{name: getattr(settings, name) for name in COST_SETTINGS},
    }


def divergences(calibration: Calibration, settings: AppSettings) -> tuple[str, ...]:
    """How this deployment's configuration differs from the one `calibration` was measured on.

    A difference means the holds were sized for a turn this deployment does not send — and
    nothing else reports it: the record still parses, still matches its model key, and still
    derives byte for byte from its evidence. Reported, never refused: §18.5 decides that a
    model whose configuration is not the measured one is still served, so this line and
    §25.3's overrun rate are what stand in for a refusal.

    Compared in both directions. A setting the deployment no longer carries but the record
    was measured with is as much a difference as a changed value: the record describes a turn
    whose shape this product can no longer reproduce, and skipping it would let a retired
    setting pass as agreement.

    The module digests are not compared here. The running process has no `pyproject.toml` to
    read the registry from, and a wheel's modules are the pinned ones by construction; the
    suite compares those, where the source is present.
    """
    measured = calibration.inputs.get("configuration")
    if not isinstance(measured, Mapping):
        return ("the record names no configuration to compare this deployment against",)
    live = serving_configuration(settings)
    reported: list[str] = []
    for name in dict.fromkeys((*live, *measured)):
        if name not in live:
            reported.append(f"{name}: measured {measured[name]!r}, this deployment does not set it")
        elif name not in measured:
            reported.append(
                f"{name}: the record does not state it, this deployment has {live[name]!r}"
            )
        elif measured[name] != live[name]:
            reported.append(f"{name}: measured {measured[name]!r}, this deployment {live[name]!r}")
    return tuple(reported)


def quantile(values: Sequence[Decimal], share: Decimal) -> Decimal:
    """The nearest-rank quantile: the smallest value at least `share` of `values` reach."""
    if not values:
        raise ValueError("A quantile of nothing is undefined.")
    ordered = sorted(values)
    rank = math.ceil(share * len(ordered))
    return ordered[max(rank, 1) - 1]


class HoldPolicy:
    """Holds, priced at the instant they are taken (§18.5)."""

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings

    def turn_usd(
        self, price: ModelPrice, dial: ReasoningTemperature, calibration: Calibration | None
    ) -> Decimal:
        """The predicted cost a turn at `dial` holds, in dollars."""
        if calibration is not None:
            return quantile(
                [shape.cost_usd(price) for shape in calibration.turns[dial]], HOLD_QUANTILE
            )
        internal, wire = _ladder()
        budget = self._settings.context_budget_tokens
        answer = call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=output_cap(self._settings, wire[dial]),
        )
        auxiliary = call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=output_cap(self._settings, internal),
        )
        return answer + auxiliary * TURN_AUXILIARY_CALLS

    def retention_usd(self, price: ModelPrice, calibration: Calibration | None) -> Decimal:
        """What a settled turn keeps back for its post-turn work, in dollars."""
        if calibration is not None:
            return quantile(
                [shape.cost_usd(price) for shape in calibration.post_turn], HOLD_QUANTILE
            )
        internal, _ = _ladder()
        return (
            call_bound_usd(
                price,
                estimated_input_tokens=self._settings.context_budget_tokens,
                max_output_tokens=output_cap(self._settings, internal),
            )
            * POST_TURN_CALLS
        )

    def turn(self, price: ModelPrice, dial: ReasoningTemperature) -> Decimal:
        """A turn's hold in whole credits."""
        return hold_credits(self.turn_usd(price, dial, calibration_for(price.key)))

    def retention(self, price: ModelPrice) -> Decimal:
        """A turn's post-turn retention in whole credits."""
        return hold_credits(self.retention_usd(price, calibration_for(price.key)))

    def typical_turn(self, price: ModelPrice, dial: ReasoningTemperature) -> Decimal | None:
        """The median measured turn at `dial`, in credits — what a student is told a turn
        usually costs (§18.8) — or `None` where the model has no calibration to say."""
        calibration = calibration_for(price.key)
        if calibration is None:
            return None
        return charge_credits(
            quantile([shape.cost_usd(price) for shape in calibration.turns[dial]], Decimal("0.5"))
        )


__all__ = [
    "CALIBRATION_DIRECTORY",
    "COST_SETTINGS",
    "HOLD_QUANTILE",
    "Calibration",
    "CalibrationError",
    "HoldPolicy",
    "TokenShape",
    "calibration_for",
    "calibration_path",
    "committed_records",
    "divergences",
    "parse_calibration",
    "quantile",
    "serving_configuration",
]
