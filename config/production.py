"""Production profile — refuses to boot without the secrets that must never fall back.

§30.3 names six variables that production requires and local/test do not:
`DATABASE_URL`, `REDIS_URL`, the provider key, both Stripe secrets, and the Track A
shared secret. Each is narrowed here from `str | None` to `str`, which makes a missing
one a validation error at construction -- the process exits before serving a request
rather than starting up and discovering the gap under load.

Why these six and not every variable: each one, if silently absent, produces a backend
that appears to work while doing something other than what it believes it is doing --
running against no database, metering against no Redis, calling no provider, taking no
payment, or reporting to Track A over an unsigned channel. The rest of the surface
degrades honestly instead: an absent Elicit key is a skipped rung of §10.1.1's source
hierarchy, not a broken deployment.

Pydantic reports *all* missing required fields in one error, so a misconfigured deploy
names everything that is wrong on the first attempt rather than one variable per
restart.

Everything else about production is inherited. In particular, §25.5's rule that a
not-configured dependency is a boot failure in production is exactly what the narrowing
below implements; there is no separate runtime check that could disagree with it.
"""

from __future__ import annotations

from typing import ClassVar

from config.base import AppSettings, Environment


class ProductionSettings(AppSettings):
    """Settings for a deployed environment."""

    environment: ClassVar[Environment] = Environment.PRODUCTION

    database_url: str
    redis_url: str
    inference_api_key: str
    stripe_secret_key: str
    stripe_webhook_secret: str
    track_a_shared_secret: str


REQUIRED_IN_PRODUCTION: tuple[str, ...] = (
    "database_url",
    "redis_url",
    "inference_api_key",
    "stripe_secret_key",
    "stripe_webhook_secret",
    "track_a_shared_secret",
)
"""The six fields `ProductionSettings` narrows to required.

Declared as data as well as as annotations so the property can be asserted directly:
`tests/config/test_settings.py` checks that this tuple and the set of fields actually
narrowed on `ProductionSettings` are the same, which stops the list and the class
drifting apart.
"""
