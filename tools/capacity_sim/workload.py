"""The scenarios: what load is offered, when, and what the provider does meanwhile.

**Two kinds of phase, because they answer different questions.**

- A **closed** phase holds a number of *concurrent sessions*. Each session is a student: they
  open a thread, send a turn, read the answer, think, and send the next, so a slow answer delays
  their next message exactly as it would in life. This is the unit the repository sizes demand
  in — "hundreds of concurrent users at launch" (§20.4) and the growth model's "peak concurrent
  sessions" (`EULEN_UNIT_ECONOMICS.md` §11.2) — so a closed phase is how a demand figure from
  those documents is put on the system.
- An **open** phase offers new single-turn sessions at a fixed arrival rate whatever the system
  does with them. A closed system slows its own arrivals when it saturates, which hides how fast a
  backlog grows; an open phase does not, so it is what measures saturation, backlog growth and
  the hard-failure paths a backlog can reach (`turn_pickup_grace_seconds`).

**The session shape is the repository's, and it is an assumption the repository labels as one.**
`economics/eulen_economics/scenarios.py` sizes peak concurrency with a 10-minute session of about
three messages (`avg_session_duration_seconds = 600`, "~3 messages per session", both marked
ASSUMED). A session here sends a geometric number of turns with that mean and waits an
exponential think time between them; with the measured turn latency the default think time makes
a three-turn session last about ten minutes, which is that shape — not a new one.

**Tier mix is a design choice, not a forecast.** No document states one. Each simulated student
is Idle, Mach or Escape with equal probability so that every priority class has enough turns for
its own admission-wait estimate; priority changes queue position only (§20.2), so the mix moves
*who* waits, not how much capacity there is.

**Every student uses the decided default reasoning setting** (Medium on the dial, `high` on the
wire — founder, 2026-09-20), the setting most turns will run at.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Final


class PhaseKind(StrEnum):
    CLOSED = "closed"
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class Mix:
    """What a session does besides chat, and how big its messages are."""

    council_share: float = 0.0
    """Of sessions whose student is entitled to Council (Mach and Escape), the share that start one
    deliberation (§13) before their first turn: N concurrent takes, N reviews, one synthesis."""
    large_context_share: float = 0.0
    """The share of sessions whose first message is a large pasted document."""
    large_context_tokens: tuple[int, int] = (100_000, 240_000)
    """The range a large message's size is drawn from, below §8.1's 262,144-token budget so the
    assembler accepts it alongside region A."""

    def __post_init__(self) -> None:
        for name in ("council_share", "large_context_share"):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be a probability, not {value}.")
        low, high = self.large_context_tokens
        if not 0 < low <= high:
            raise ValueError("The large-context range must be positive and ordered.")


@dataclass(frozen=True, slots=True)
class Phase:
    """One stretch of a scenario."""

    name: str
    kind: PhaseKind
    seconds: float
    level: float
    """Concurrent sessions (closed) or new sessions per second (open)."""
    warmup_seconds: float = 0.0
    """The start of the phase that is excluded from its steady-state statistics."""
    mix: Mix = field(default_factory=Mix)
    provider: Mapping[str, Any] = field(default_factory=dict)
    """Behaviour changes sent to the provider when the phase begins (`provider.Behaviour`)."""

    def __post_init__(self) -> None:
        if self.seconds <= 0:
            raise ValueError(f"Phase {self.name!r} must last a positive time.")
        if self.level < 0:
            raise ValueError(f"Phase {self.name!r} has a negative level.")
        if not 0 <= self.warmup_seconds < self.seconds:
            raise ValueError(f"Phase {self.name!r}'s warm-up must be shorter than the phase.")


@dataclass(frozen=True, slots=True)
class SessionShape:
    """How a closed-phase session behaves (see the module docstring)."""

    mean_turns: float = 3.0
    mean_think_seconds: float = 60.0
    max_turns: int = 12

    def __post_init__(self) -> None:
        if self.mean_turns < 1 or self.mean_think_seconds < 0 or self.max_turns < 1:
            raise ValueError("A session needs at least one turn and a non-negative think time.")


@dataclass(frozen=True, slots=True)
class Scenario:
    """A named sequence of phases, run once, in real time."""

    name: str
    purpose: str
    phases: tuple[Phase, ...]
    shape: SessionShape = field(default_factory=SessionShape)
    tier_shares: Mapping[str, float] = field(
        default_factory=lambda: {"idle": 1 / 3, "mach": 1 / 3, "escape": 1 / 3}
    )
    users: int = 0
    """How many students are seeded. Zero means `required_users`, which is enough that no
    student needs a second session inside one credit window."""
    drain_seconds: float = 900.0
    """How long, after the last phase, in-flight work is given to finish before the run stops."""
    seed: int = 20261010
    """Every random choice in the run — students, arrivals, the provider's draws — follows it."""

    def __post_init__(self) -> None:
        if not self.phases:
            raise ValueError(f"Scenario {self.name!r} has no phases.")
        total = sum(self.tier_shares.values())
        if abs(total - 1.0) > 1e-9 or set(self.tier_shares) - {"idle", "mach", "escape"}:
            raise ValueError("Tier shares must be idle/mach/escape and sum to one.")

    @property
    def seconds(self) -> float:
        return sum(phase.seconds for phase in self.phases)

    def required_users(self) -> int:
        """How many students to seed so a student is rarely reused within one run.

        A closed phase starts about `level × seconds / mean session` sessions, and the mean
        session is far longer than `MIN_SESSION_SECONDS`, so dividing by it over-provisions. An
        open phase starts `level × seconds` in expectation and is given three standard deviations
        of headroom. The driver reuses students least-recently-used and never runs two sessions
        for one student at once; a reuse that met an exhausted credit window would be refused
        with §18.8's typed error, which the analysis counts and which invalidates the run's
        capacity reading rather than passing for a capacity effect.
        """
        if self.users:
            return self.users
        needed = 0.0
        for phase in self.phases:
            if phase.kind is PhaseKind.CLOSED:
                needed += phase.level * (1 + phase.seconds / MIN_SESSION_SECONDS)
            else:
                expected = phase.level * phase.seconds
                needed += expected + 3 * expected**0.5
        return int(needed) + 50

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


MIN_SESSION_SECONDS: Final = 120.0
"""A lower bound on the *mean* session at the default reasoning setting. A session averages
three turns and two think times (`SessionShape`); the measured ungrounded turn at wire `high`
has a 10th percentile of 40.8 s (`eval/thinking/`), so three turns alone average well above
120 s and dividing by it over-provisions students."""

MINUTE: Final = 60.0


def _closed(name: str, sessions: float, minutes: float, warmup: float, **kwargs: Any) -> Phase:
    return Phase(name, PhaseKind.CLOSED, minutes * MINUTE, sessions, warmup * MINUTE, **kwargs)


def _open(name: str, rate: float, minutes: float, warmup: float, **kwargs: Any) -> Phase:
    return Phase(name, PhaseKind.OPEN, minutes * MINUTE, rate, warmup * MINUTE, **kwargs)


MIXED: Final = Mix(council_share=0.2, large_context_share=0.05)

SCENARIOS: Final[Mapping[str, Scenario]] = {
    scenario.name: scenario
    for scenario in (
        Scenario(
            name="smoke",
            purpose="Proves the harness end to end before any result is read; not a result.",
            phases=(_closed("smoke", 10, 6, 1, mix=Mix(council_share=0.5)),),
            drain_seconds=600,
        ),
        Scenario(
            name="stepped",
            purpose=(
                "Locates the knee: closed-loop concurrency stepped through and past the "
                "provider limit, each step held long enough for steady state."
            ),
            phases=tuple(
                _closed(f"step-{sessions}", sessions, 14, 6)
                for sessions in (50, 100, 200, 300, 400, 600)
            ),
        ),
        Scenario(
            name="stepped-replicate",
            purpose=(
                "The stepped scenario again on its own runner with its own seed, so the knee's "
                "position is checked between independent runs and not only within one."
            ),
            phases=tuple(
                _closed(f"step-{sessions}", sessions, 14, 6)
                for sessions in (50, 100, 200, 300, 400, 600)
            ),
            seed=7919,
        ),
        Scenario(
            name="sustained",
            purpose=(
                "Steady state at 'hundreds of concurrent users' (§20.4) just under the knee "
                "the analytic model predicts, long enough for batch-means intervals."
            ),
            phases=(_closed("sustained-250", 250, 50, 8),),
        ),
        Scenario(
            name="spike",
            purpose=(
                "A sudden exam-period burst from a calm baseline, and recovery from it: "
                "what queues, what fails, and how long the backlog takes to clear."
            ),
            phases=(
                _closed("baseline-100", 100, 12, 6),
                _closed("burst-800", 800, 12, 0),
                _closed("recovery-100", 100, 30, 0),
            ),
        ),
        Scenario(
            name="soak",
            purpose=(
                "Two hours at a steady 200 sessions: memory growth, connection stability "
                "and latency drift in every process."
            ),
            phases=(_closed("soak-200", 200, 125, 5),),
        ),
        Scenario(
            name="saturation",
            purpose=(
                "Open-loop arrivals ramped past capacity, then stopped: the throughput "
                "ceiling, backlog growth, the hard-failure paths, and the drain."
            ),
            phases=(
                _open("open-0.5", 0.5, 10, 4),
                _open("open-1.0", 1.0, 10, 4),
                _open("open-1.5", 1.5, 10, 4),
                _open("open-2.5", 2.5, 10, 0),
                _open("arrivals-stopped", 0.0, 25, 0),
            ),
        ),
        Scenario(
            name="mixed",
            purpose=(
                "Foreground chat with background work competing for the same provider "
                "slots: Council fan-out, post-turn jobs, and large-context turns."
            ),
            phases=(_closed("mixed-250", 250, 40, 8, mix=MIXED),),
        ),
        Scenario(
            name="faults",
            purpose=(
                "The provider misbehaving as DeepInfra documents it can: 429s under the "
                "limit when busy, then a full outage — §20.5's breaker, honest failure, "
                "released holds, and recovery."
            ),
            phases=(
                _closed("healthy-150", 150, 10, 5),
                _closed("busy-429-5pct", 150, 10, 0, provider={"busy_429_probability": 0.05}),
                _closed(
                    "outage", 150, 3, 0, provider={"busy_429_probability": 0.0, "outage": True}
                ),
                _closed("recovered-150", 150, 17, 0, provider={"outage": False}),
            ),
        ),
    )
}


def scenario_named(name: str) -> Scenario:
    try:
        return SCENARIOS[name]
    except KeyError:
        raise KeyError(f"No scenario {name!r}; known: {sorted(SCENARIOS)}.") from None


__all__ = [
    "MIN_SESSION_SECONDS",
    "SCENARIOS",
    "Mix",
    "Phase",
    "PhaseKind",
    "Scenario",
    "SessionShape",
    "scenario_named",
]
