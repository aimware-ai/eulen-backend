"""What an action is predicted to cost, from what was measured (§18.5, §18.8).

**Nothing is held** (§32.155). An action starts while its pool's windows have something left
and is charged what it cost once it has finished, so no figure here decides whether a message
may start. What the predictions are for:

- what a student is told a turn usually costs (`typical_turn`, §18.8): the median measured turn;
- the room an action of several calls says its later ones need under the 31-day ceiling
  before it starts (`predicted_input`, `predicted_output`; `CreditService.reserve`'s `room`);
- what the absorbed budget is asked for before a call Eulen would pay for (§18.9).

**The names are from the holds this once sized.** Until §32.155 every action took its predicted
cost before its work and was refunded down to the charge, and this module sized that hold.
`HOLD_QUANTILE`, `held_quantile`, this file's own name and `eval/economics/holds/` keep the
word, because the records and the evidence they name carry it.

**Calibration stores tokens, never dollars.** A calibration record is the per-turn token
triple of every measured turn, for one model (`calibration/<provider>/<tier>/<model>.json`,
written by `tools.economics_calibration derive`). A prediction is priced from it at the instant
it is read, so a price change moves every prediction with no re-measurement — and a *model*
change, whose token behaviour is genuinely different, needs a new record.

**A prediction is not a bound, and the 31-day ceiling never clears a call at one** (§32.108).
What a call can cost at worst is checked as it leaves, on its real prompt
(`CreditService.open_call`). `predicted_output` reads what calls of the same purpose and level
have written.

**A model with no calibration is not refused.** Pricing is what the product cannot run without
(`eulen.accounts.pricing.readiness`). Without a record nobody is told what a turn usually costs
(`typical_turn` is `None`) and a call is predicted to write its whole cap. The process says so
when it starts beside such a model (`eulen.accounts.credits`), because nothing else would.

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
  the turns were measured on says so rather than being assumed correct.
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
from eulen.accounts.pricing.catalog import ModelKey, ModelPrice
from eulen.accounts.pricing.units import charge_credits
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
rest of the surface — credentials, endpoints, rate limits, queue depths, the settings of
actions no chat turn runs (`deep_research_*`) — because a
change to those cannot move a measured turn's token shape, and a fingerprint that fired on them
would be turned off. **Skills are absent because they are not settings**: Eulen's library is
model-visible code (`services/skills.py`), so a change to a skill's text, the menu or the selection
call changes the bytes a turn sends through the calibration record's module fingerprint
(`[tool.eulen.model_experience].paths`), not through this list.

`divergences` and the pricing suite both read this list; the latter asserts every name still
exists on `AppSettings`, so a rename fails the build instead of quietly dropping a field out
of the comparison.
"""

HOLD_QUANTILE: Final = Decimal("0.97")
"""The share of measured work a prediction is drawn at, so that no more than one action in
twenty the prediction has not seen costs more than it (§32.109). Named for the hold it sized
until §32.155; it now sizes only what an action is predicted to cost.

**Measured, not assumed.** Holding out each of 18 scenarios in turn, 0.95 and 0.96 each left a level
at 5.56% of its turns over the figure, and 0.97 left every level at 2.78%
(`eval/reservations/hold_validation.json`). The rank is the conformal one (`held_quantile`), because
a sample's nearest-rank percentile is exceeded by more than its share of what comes after it."""

CHAT_PURPOSE: Final = "chat"
"""The purpose whose measurements stand in for one no record measured (§32.108)."""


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
    did not measure has no entry, and nobody is told what a turn at it usually costs."""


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
    )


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
    """`key`'s shipped calibration, or `None`."""
    return _read_record(key)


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
    """`key`'s measured calls, or `None`."""
    return _read_call_shapes(key)


def _shape(
    table: Mapping[str, Mapping[str, tuple[int, ...]]], purpose: str, level: str
) -> tuple[int, ...] | None:
    levels = table.get(purpose)
    return None if levels is None else levels.get(level, levels.get("*"))


def _token_quantile(counts: Sequence[int]) -> int:
    return int(held_quantile([Decimal(count) for count in counts]))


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

    A difference means the record describes a turn this deployment does not send — and
    nothing else reports it: the record still parses, still matches its model key, and still
    derives byte for byte from its evidence. Reported, never refused: a model whose
    configuration is not the measured one is still served, so this line is what stands in
    for a refusal.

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


def held_quantile(values: Sequence[Decimal], share: Decimal = HOLD_QUANTILE) -> Decimal:
    """The value a prediction from `values` should name to cover `share` of what comes next.

    The `(n + 1) * share`-th smallest, the rank that gives at least `share` coverage of one more
    draw from the same distribution. A sample too small to have that rank names its largest.
    """
    if not values:
        raise ValueError("A quantile of nothing is undefined.")
    ordered = sorted(values)
    rank = math.ceil((len(ordered) + 1) * share)
    return ordered[min(rank, len(ordered)) - 1]


def predicted_output(price: ModelPrice, purpose: str, level: str, *, cap: int) -> int:
    """The output a `purpose` call at `level` is predicted to write: the held quantile of
    those measured (`HOLD_QUANTILE`), never above the `cap` it is sent with (§32.108).

    A purpose no record measured is predicted from a chat answer at the same level, the
    nearest thing that was. A model with no record at all is predicted to write its `cap`.
    """
    shapes = call_shapes_for(price.key)
    if shapes is None:
        return cap
    counts = _shape(shapes.output_tokens, purpose, level)
    if counts is None:
        counts = _shape(shapes.output_tokens, CHAT_PURPOSE, level)
    return cap if counts is None else min(cap, _token_quantile(counts))


def predicted_input(price: ModelPrice, purpose: str, level: str) -> int | None:
    """The prompt a `purpose` call is predicted to send, for a call whose prompt does not
    exist yet — a report's synthesis, at the moment its run opens — or `None`."""
    shapes = call_shapes_for(price.key)
    counts = None if shapes is None else _shape(shapes.input_tokens, purpose, level)
    return None if counts is None else _token_quantile(counts)


def typical_turn(price: ModelPrice, level: str) -> Decimal | None:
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
    "CALL_SHAPES_DIRECTORY",
    "COST_SETTINGS",
    "HOLD_QUANTILE",
    "Calibration",
    "CalibrationError",
    "CallShapes",
    "TokenShape",
    "calibration_for",
    "calibration_path",
    "call_shapes_for",
    "call_shapes_path",
    "committed_records",
    "divergences",
    "held_quantile",
    "parse_calibration",
    "parse_call_shapes",
    "predicted_input",
    "predicted_output",
    "quantile",
    "serving_configuration",
    "typical_turn",
]
