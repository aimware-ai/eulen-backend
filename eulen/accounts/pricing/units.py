"""The credit, defined (§18.3).

**One credit is one tenth of a US cent of cost.** Not a message, not a token shape, not a
peg to whichever model is serving this month: a fixed amount of the money a student's
actions cost Eulen to perform. That is the decision this module encodes — founder,
2026-09-27 — and the reason it is a constant rather than configuration: every balance,
every ledger line and every capacity in §18.1 is denominated in it, so changing it is a
re-denomination with a migration, never a setting.

**What follows from a fixed-dollar credit.** A student is charged exactly what their
action cost at the catalogued price of the model and vendors that served it
(`eulen.accounts.pricing.catalog`), divided by `CREDIT_USD`. When a provider's price rises, the same
action costs more credits and a window buys fewer of them; when it falls, more. The
company's cost of a window is `capacity × CREDIT_USD` whatever the model, which is what
makes §18.1's worst-case bound a closed-form number instead of an estimate.

**Rounding is always in the company's favour, and always negligible.** A charge is rounded
*up* to the micro-credit (`$10⁻⁹`); a grant of purchased credits is rounded *down*. Holds
are whole credits, rounded up, and refunded. Nothing else is rounded.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Final

CREDIT_USD: Final = Decimal("0.001")
"""The cost one credit stands for, in US dollars. 1,000 credits = $1.00."""

MICRO_CREDIT: Final = Decimal("0.000001")
"""The smallest amount a balance or a charge carries — `metering.CREDIT_SCALE` places."""

WHOLE: Final = Decimal(1)


def charge_credits(usd: Decimal) -> Decimal:
    """What `usd` of cost charges a student: rounded up to the micro-credit."""
    if usd < 0:
        raise ValueError("A cost is never negative.")
    return (usd / CREDIT_USD).quantize(MICRO_CREDIT, rounding=ROUND_CEILING)


def grant_credits(usd: Decimal, *, price_per_credit_usd: Decimal) -> Decimal:
    """How many credits `usd` of payment buys at `price_per_credit_usd`: rounded down."""
    if usd < 0 or price_per_credit_usd <= 0:
        raise ValueError("A grant needs a non-negative amount and a positive price.")
    return (usd / price_per_credit_usd).quantize(MICRO_CREDIT, rounding=ROUND_FLOOR)


def hold_credits(usd: Decimal) -> Decimal:
    """What a hold of `usd` of predicted cost reserves: rounded up to a whole credit.

    Whole because a hold is shown to a student as what an action needs to start, and it is
    refunded down to the exact charge, so rounding it up costs nobody anything.
    """
    if usd < 0:
        raise ValueError("A predicted cost is never negative.")
    return (usd / CREDIT_USD).quantize(WHOLE, rounding=ROUND_CEILING)


def usd_of(amount: Decimal) -> Decimal:
    """The cost `amount` credits stand for."""
    return amount * CREDIT_USD


__all__ = [
    "CREDIT_USD",
    "MICRO_CREDIT",
    "charge_credits",
    "grant_credits",
    "hold_credits",
    "usd_of",
]
