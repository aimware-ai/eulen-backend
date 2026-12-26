"""Students for the simulation, created through the product's own account and plan code.

**Seeded rather than signed up, and why that is the honest choice.** A first authenticated
request provisions an account through §6.3's abuse ladder, which correlates device fingerprints
and addresses; thousands of students arriving from one load generator's address would be
challenged and soft-blocked, which is the ladder working — and a capacity run that measured it
would be measuring signup abuse controls. The students that matter at an exam-week peak already
exist. So each is created with `create_account`, the function the provisioning path itself calls
(its identity row, device signal and Track A event included), under a distinct synthetic
fingerprint, and put on its plan with `transition`, the function the Stripe webhook calls.
Nothing is inserted around the product's own code.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from config.base import AppSettings
from eulen.accounts import consent
from eulen.accounts.identity import LAUNCH_PROVIDER
from eulen.accounts.service import create_account
from eulen.accounts.subscriptions import (
    BillingInterval,
    SubscriptionStatus,
    Tier,
    TransitionReason,
    transition,
)
from eulen.data.engine import Database
from eulen.security.abuse import RequestFingerprint

SEED_CONCURRENCY = 16
"""Accounts created at once. Bounded so seeding never holds more of the pool than it has."""


@dataclass(frozen=True, slots=True)
class Student:
    user_id: str
    subject: str
    email: str
    tier: str


def _hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def fingerprint(index: int) -> RequestFingerprint:
    """A distinct synthetic fingerprint per student, so no two share a device or address."""
    return RequestFingerprint(
        signal_hash=_hashed(f"capacity-sim-device-{index}"),
        ip_hash=_hashed(f"10.{index // 65536 % 256}.{index // 256 % 256}.{index % 256}"),
        asn=None,
        header_hash=_hashed(f"capacity-sim-headers-{index}"),
    )


def tiers_for(count: int, shares: dict[str, float], rng: random.Random) -> list[Tier]:
    """`count` tiers in `shares`' proportions (largest-remainder rounding), shuffled."""
    exact = {tier: count * share for tier, share in shares.items()}
    counts = {tier: int(value) for tier, value in exact.items()}
    remainder = count - sum(counts.values())
    for tier in sorted(exact, key=lambda key: exact[key] - counts[key], reverse=True)[:remainder]:
        counts[tier] += 1
    tiers = [Tier(tier) for tier, number in counts.items() for _ in range(number)]
    rng.shuffle(tiers)
    return tiers


async def seed(
    settings: AppSettings, count: int, shares: dict[str, float], seed_value: int
) -> list[Student]:
    """Create `count` verified students on their plans; returns them in creation order."""
    rng = random.Random(seed_value)
    tiers = tiers_for(count, shares, rng)
    database = Database(settings)
    gate = asyncio.Semaphore(SEED_CONCURRENCY)
    now = datetime.now(UTC)

    async def one(index: int, tier: Tier) -> Student:
        subject = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        email = f"student{index}@capacity-sim.invalid"
        async with gate, database.session() as session:
            user = await create_account(
                session,
                provider=LAUNCH_PROVIDER,
                subject=subject,
                email=email,
                email_verified=True,
                fingerprint=fingerprint(index),
                now=now,
            )
            await consent.accept(session, user.id, language=user.preferred_language)
            if tier is not Tier.IDLE:
                await transition(
                    session,
                    user.id,
                    tier=tier,
                    status=SubscriptionStatus.ACTIVE,
                    reason=TransitionReason.CHECKOUT,
                    at=now,
                    billing_interval=BillingInterval.YEAR,
                )
            return Student(user_id=str(user.id), subject=subject, email=email, tier=tier.value)

    try:
        return list(await asyncio.gather(*(one(i, tier) for i, tier in enumerate(tiers))))
    finally:
        await database.dispose()


def save(students: list[Student], path: Path) -> None:
    path.write_text(json.dumps([asdict(student) for student in students]), "utf-8")


def read(path: Path) -> list[Student]:
    return [Student(**entry) for entry in json.loads(path.read_text("utf-8"))]


__all__ = ["SEED_CONCURRENCY", "Student", "fingerprint", "read", "save", "seed", "tiers_for"]
