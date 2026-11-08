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

**A hold is not a bound, and the 31-day ceiling never reads one** (§32.108). What a call can
cost at worst is checked as it leaves, on its real prompt (`CreditService.open_call`). So every
hold here can be a prediction, including the calls that hold no calibration of a whole turn:
`predicted_output` reads what calls of the same purpose and level have written.

**A model with no calibration is not refused; it is held conservatively.** Pricing is what
the product cannot run without (`eulen.accounts.pricing.readiness`); a calibration only makes holds
tighter. Without one, a turn holds the sum of every call it can make at its hard bound
(`eulen.accounts.pricing.bounds`) — larger, refunded all the same, and correct from the first turn.
Larger is a long way larger: tens of times a calibrated hold, enough to keep a student with a
small balance from starting a turn they could afford. The process therefore says so when it
starts beside such a model (`eulen.accounts.credits`), because nothing else would: a hold at its
hard bound never overruns, so §25.3's overrun rate cannot notice it.

**A record belongs to a configuration, not only to a model.** What a turn costs is decided by more
than the model's name: the context budget, the output bounds, the reasoning levels, the retrieval
models and the modules that author or size what is sent. A record therefore carries the `inputs` it
was measured under — `serving_configuration`'s settings and a digest of every declared model-visible
module — and a change to any of them makes the record a description of a turn the product no longer
sends. Three things read that:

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
from eulen.accounts.pricing.bounds import call_bound_usd, output_cap
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice
from eulen.accounts.pricing.units import charge_credits, hold_credits
from eulen.accounts.reasoning import reasoning_levels

CALIBRATION_DIRECTORY: Final = Path(__file__).with_name("calibration")
CALL_SHAPES_DIRECTORY: Final = Path(__file__).with_name("call_shapes")
"""What each kind of call measured, for the predictions that have no whole-turn record to read
(§32.108): one file per model, written by `tools.reservation_evidence derive`."""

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
    "inference_max_output_tokens",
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

CHAT_PURPOSE: Final = "chat"
"""The purpose whose measurements stand in for one no record measured (§32.108)."""

TURN_AUXILIARY_CALLS: Final = 3
"""The internal-level calls one turn can make besides its answer when no calibration says
otherwise: the router before it, the memory judge and the title after it (§11.3, §9.5).
Compaction runs at the student's level and is bounded with the answer."""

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

    turns: Mapping[str, tuple[TokenShape, ...]]
    """Every call a turn made — answer, router, memory judge, title, memory embeddings —
    summed per turn, keyed by the reasoning level the turn was sent at. A level the record
    did not measure has no entry, and a turn at it is held at its hard bounds."""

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
    if not isinstance(turns_raw, dict) or not turns_raw:
        raise CalibrationError("A calibration record carries `turns` by reasoning level.")
    turns = {str(level): _shapes(shapes, f"turns.{level}") for level, shapes in turns_raw.items()}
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


@dataclass(frozen=True, slots=True)
class CalibrationProxy:
    """A served model whose holds are read from another model's measured record.

    `levels` maps each of the served model's reasoning levels onto the level the record
    measured whose wire effort is the same or, where the record measured no such level, the
    least intensive one above it — so a proxied hold is never smaller than its own measurement
    would be expected to be.
    """

    measured: ModelKey
    levels: Mapping[str, str]


# Why `deepseek-flash` has a proxy: hold calibration is on hold (founder, 2026-11-07), and
# without a record every turn holds its calls' hard bounds — at DeepSeek's prices more than any
# tier's five-hour window, so no student could start a turn. The record measured an earlier
# checkpoint of the served model's family; measuring the served model replaces this
# (EULEN_BACKEND_ARCHITECTURE.md §32.106).
CALIBRATION_PROXIES: Final[Mapping[ModelKey, CalibrationProxy]] = {
    ModelKey(provider="deepseek", model="deepseek-flash", service_tier="standard"): (
        CalibrationProxy(
            measured=ModelKey(
                provider="deepinfra",
                model="deepseek-ai/DeepSeek-V4-Flash-0731",
                service_tier="standard",
            ),
            # The record's dials sent one effort above their name (the 2026-08-25 ladder):
            # `low` sent `medium`, `medium` sent `high`, `high` sent `max`. `none` and `low`
            # were never sent for an answer, so they take the least intensive measured turn.
            levels={"none": "low", "low": "low", "high": "medium", "max": "high"},
        )
    ),
}
"""Served models held from another model's record until their own is measured.

A record of the served model's own, once committed, takes precedence: the proxy is read only
where `calibration_path(key)` holds nothing. `divergences` reports the record's configuration
against the deployment's at startup, as for any record measured elsewhere."""


def _read_record(key: ModelKey) -> Calibration | None:
    path = calibration_path(key)
    if not path.exists():
        return None
    calibration = parse_calibration(json.loads(path.read_text(encoding="utf-8")))
    if calibration.key != key:
        raise CalibrationError(f"{path} describes {calibration.key}, not {key}.")
    return calibration


@cache
def calibration_for(key: ModelKey) -> Calibration | None:
    """`key`'s shipped calibration — its own record, else its declared proxy's — or `None`."""
    own = _read_record(key)
    if own is not None:
        return own
    proxy = CALIBRATION_PROXIES.get(key)
    if proxy is None:
        return None
    measured = _read_record(proxy.measured)
    if measured is None:
        raise CalibrationError(f"{key}'s proxy names {proxy.measured}, which has no record.")
    missing = sorted(set(proxy.levels.values()) - set(measured.turns))
    if missing:
        raise CalibrationError(f"{key}'s proxy maps onto levels its record lacks: {missing}")
    return Calibration(
        key=key,
        measured_on=measured.measured_on,
        evidence=measured.evidence,
        inputs=measured.inputs,
        turns={level: measured.turns[dial] for level, dial in proxy.levels.items()},
        post_turn=measured.post_turn,
    )


@dataclass(frozen=True, slots=True)
class CallShapes:
    """One model's measured calls, by purpose and reasoning level (§32.108).

    Tokens, never dollars, for `Calibration`'s reason. `*` under a purpose is every level
    pooled: a purpose whose calls were not recorded with their level, or that is only ever
    sent at one.
    """

    key: ModelKey
    measured_on: str
    evidence: tuple[str, ...]
    output_tokens: Mapping[str, Mapping[str, tuple[int, ...]]]
    input_tokens: Mapping[str, Mapping[str, tuple[int, ...]]]


def _token_table(raw: object, where: str) -> dict[str, dict[str, tuple[int, ...]]]:
    if not isinstance(raw, dict):
        raise CalibrationError(f"{where} must map a purpose to its levels.")
    table: dict[str, dict[str, tuple[int, ...]]] = {}
    for purpose, levels in raw.items():
        if not isinstance(levels, dict):
            raise CalibrationError(f"{where}.{purpose} must map a level to its token counts.")
        table[str(purpose)] = {}
        for level, counts in levels.items():
            if (
                not isinstance(counts, list)
                or not counts
                or not all(isinstance(count, int) and count >= 0 for count in counts)
            ):
                raise CalibrationError(f"{where}.{purpose}.{level} must be non-empty counts.")
            table[str(purpose)][str(level)] = tuple(counts)
    return table


def parse_call_shapes(document: Mapping[str, object]) -> CallShapes:
    if document.get("schema") != CALIBRATION_SCHEMA:
        raise CalibrationError(f"Call shapes schema {document.get('schema')!r} is not supported.")
    evidence = document.get("evidence")
    measured_on = document.get("measured_on")
    if not isinstance(measured_on, str) or not isinstance(evidence, list):
        raise CalibrationError("A call-shape record states when and from what it was measured.")
    return CallShapes(
        key=ModelKey(
            provider=str(document.get("provider")),
            model=str(document.get("model")),
            service_tier=str(document.get("service_tier")),
        ),
        measured_on=measured_on,
        evidence=tuple(str(item) for item in evidence),
        output_tokens=_token_table(document.get("output_tokens"), "output_tokens"),
        input_tokens=_token_table(document.get("input_tokens"), "input_tokens"),
    )


def call_shapes_path(key: ModelKey) -> Path:
    """Where `key`'s measured calls live, named as its calibration record is."""
    return (
        CALL_SHAPES_DIRECTORY
        / key.provider
        / key.service_tier
        / f"{key.model.replace('/', '--')}.json"
    )


def _read_call_shapes(key: ModelKey) -> CallShapes | None:
    path = call_shapes_path(key)
    if not path.exists():
        return None
    shapes = parse_call_shapes(json.loads(path.read_text(encoding="utf-8")))
    if shapes.key != key:
        raise CalibrationError(f"{path} describes {shapes.key}, not {key}.")
    return shapes


@cache
def call_shapes_for(key: ModelKey) -> CallShapes | None:
    """`key`'s measured calls — its own, else those of the model its calibration proxies."""
    own = _read_call_shapes(key)
    if own is not None:
        return own
    proxy = CALIBRATION_PROXIES.get(key)
    return None if proxy is None else _read_call_shapes(proxy.measured)


def _shape(
    table: Mapping[str, Mapping[str, tuple[int, ...]]], purpose: str, level: str
) -> tuple[int, ...] | None:
    levels = table.get(purpose)
    return None if levels is None else levels.get(level, levels.get("*"))


def _token_quantile(counts: Sequence[int]) -> int:
    return int(quantile([Decimal(count) for count in counts], HOLD_QUANTILE))


def serving_configuration(settings: AppSettings) -> dict[str, Any]:
    """Everything besides the model's own behaviour that decides a turn's tokens.

    The record stores this, `CreditService` computes it from the running deployment, and the
    suite computes it from the settings the calibration declares — the same function in all
    three, so a comparison between them is a comparison of like with like rather than of a
    record against a hand-built copy of itself.

    Key order is fixed by this function and preserved by `json.dumps`, so two runs of the
    same configuration serialise to the same bytes.
    """
    levels = reasoning_levels(settings)
    return {
        "provider": settings.inference_provider,
        "model": settings.inference_model,
        "service_tier": settings.inference_service_tier,
        "reasoning_levels": {"levels": list(levels.levels), "internal": levels.internal},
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

    def turn_usd(self, price: ModelPrice, level: str, calibration: Calibration | None) -> Decimal:
        """The predicted cost a turn at reasoning `level` holds, in dollars.

        A record that measured `level` predicts it; otherwise the turn holds every call it can
        make at its hard bound — including when the record is for this model but measured a
        different set of levels, because a level it never saw has no measurement to stand on.
        """
        if calibration is not None and level in calibration.turns:
            return quantile(
                [shape.cost_usd(price) for shape in calibration.turns[level]], HOLD_QUANTILE
            )
        internal = reasoning_levels(self._settings).internal
        budget = self._settings.context_budget_tokens
        answer = call_bound_usd(
            price,
            estimated_input_tokens=budget,
            max_output_tokens=output_cap(self._settings, level),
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
        internal = reasoning_levels(self._settings).internal
        return (
            call_bound_usd(
                price,
                estimated_input_tokens=self._settings.context_budget_tokens,
                max_output_tokens=output_cap(self._settings, internal),
            )
            * POST_TURN_CALLS
        )

    def turn(self, price: ModelPrice, level: str) -> Decimal:
        """A turn's hold in whole credits."""
        return hold_credits(self.turn_usd(price, level, calibration_for(price.key)))

    def retention(self, price: ModelPrice) -> Decimal:
        """A turn's post-turn retention in whole credits."""
        return hold_credits(self.retention_usd(price, calibration_for(price.key)))

    def predicted_output(self, price: ModelPrice, purpose: str, level: str, *, cap: int) -> int:
        """The output a `purpose` call at `level` is predicted to write: the 95th percentile of
        those measured, never above the `cap` it is sent with (§32.108).

        A purpose no record measured is predicted from a chat answer at the same level, the
        nearest thing that was. A model with no record at all holds its `cap`: larger, and
        refunded all the same, as a turn with no calibration is held at its hard bounds.
        """
        shapes = call_shapes_for(price.key)
        if shapes is None:
            return cap
        counts = _shape(shapes.output_tokens, purpose, level)
        if counts is None:
            counts = _shape(shapes.output_tokens, CHAT_PURPOSE, level)
        return cap if counts is None else min(cap, _token_quantile(counts))

    def predicted_input(self, price: ModelPrice, purpose: str, level: str) -> int | None:
        """The prompt a `purpose` call is predicted to send, for a call whose prompt does not
        exist yet — a report's synthesis, at the moment its run opens — or `None`."""
        shapes = call_shapes_for(price.key)
        counts = None if shapes is None else _shape(shapes.input_tokens, purpose, level)
        return None if counts is None else _token_quantile(counts)

    def typical_turn(self, price: ModelPrice, level: str) -> Decimal | None:
        """The median measured turn at `level`, in credits — what a student is told a turn
        usually costs (§18.8) — or `None` where no calibration measured that level."""
        calibration = calibration_for(price.key)
        if calibration is None or level not in calibration.turns:
            return None
        return charge_credits(
            quantile([shape.cost_usd(price) for shape in calibration.turns[level]], Decimal("0.5"))
        )


__all__ = [
    "CALIBRATION_DIRECTORY",
    "CALIBRATION_PROXIES",
    "CALL_SHAPES_DIRECTORY",
    "COST_SETTINGS",
    "HOLD_QUANTILE",
    "Calibration",
    "CalibrationError",
    "CalibrationProxy",
    "CallShapes",
    "HoldPolicy",
    "TokenShape",
    "calibration_for",
    "calibration_path",
    "call_shapes_for",
    "call_shapes_path",
    "committed_records",
    "divergences",
    "parse_calibration",
    "parse_call_shapes",
    "quantile",
    "serving_configuration",
]
