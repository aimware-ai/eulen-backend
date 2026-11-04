"""The persistence layer: Postgres, Redis and object storage (§4).

Not one of §1's eleven functional areas, and deliberately so — it is the second
cross-cutting package, alongside `observability`. Every functional area stores
something; none of them owns storage. The dependency direction is the same one-way
rule: this package imports from no functional area. `tests/eulen/test_package_layout.py`
holds that it is not one. The `layers` contract holds that its modules import none, and the
same test holds that for the migrations, which no contract sees.

**What this package is for is portability.** §32.67 decides that no vendor may become
the platform Eulen is built into, and that decision is only worth anything if it is
enforced by construction rather than by intention. Concretely, in this package:

- Postgres is reached through **SQLAlchemy 2.x async over a direct connection**, using
  **standard PostgreSQL plus pgvector and nothing else** — no vendor extension, no
  PostgREST, no vendor client library, no database function standing in for
  application logic, and no RLS (§32.3, §32.21, §32.67). `tests/eulen/data/test_portability.py`
  asserts each of those against the migration set and the source tree, and the
  migrations are applied in CI to a plain Postgres image carrying only `pgvector`,
  which is what turns "portable to Railway Postgres" into a fact.
- Redis is reached over the **standard wire protocol** on a connection string, so the
  provider is a URL (§32.6).
- Object storage is reached over the **S3 API** through `boto3`, so the provider is an
  endpoint plus credentials (§32.5).

**Nothing here is a domain model.** §4.2's tables arrive with the phases that own them.
The only table this package defines is `due_work`, because §24.4's scheduling mechanism
*is* infrastructure: one durable table and one claiming rule, shared by every phase that
later schedules anything.

`register_dependencies` is the single entry point the application calls at startup. It
gives `/health/ready` a probe per configured dependency — which is what lets readiness
distinguish "not configured" from "configured but failing" for real rather than
reporting `not_checked` forever (§25.5).
"""

from __future__ import annotations

from config.base import AppSettings
from eulen.data.base import Base, UserScopedMixin
from eulen.data.engine import (
    Database,
    normalise_database_url,
)
from eulen.data.objects import (
    ObjectStorage,
    StoragePrefix,
    content_addressed_key,
    sha256_digest,
)
from eulen.data.redis import (
    NAMESPACE,
    Cache,
    KeyRole,
    RedisConnection,
    namespaced_key,
)
from eulen.data.scheduling import DueWork, DueWorkRepository
from eulen.observability.health import Dependency, DependencyRegistry
from eulen.observability.health import registry as health_registry

POSTGRES = "postgres"
"""Readiness name for the primary database.

Named for the technology rather than for the host, exactly as the configuration surface
is (§30.3): the answer to "is the database reachable" must not change wording when the
database moves from Supabase to Railway.
"""

REDIS = "redis"
"""Readiness name for Redis."""

OBJECT_STORAGE = "object_storage"
"""Readiness name for the S3-compatible object store."""


def register_dependencies(
    settings: AppSettings,
    database: Database,
    redis: RedisConnection,
    storage: ObjectStorage,
    registry: DependencyRegistry | None = None,
) -> None:
    """Register Postgres, Redis and object storage with the readiness registry (§25.5).

    Each dependency is registered with both halves §25.5 requires and keeps apart: a
    configuration predicate, which costs no I/O and is what separates `not_configured`
    from everything else, and a probe, which costs a round trip and is what separates
    `ok` from `failing`. Neither is inferred from the other — a configured dependency
    that has never been probed is never reported `ok`.

    The clients are passed in rather than constructed here so that the objects readiness
    probes are the same objects the application serves requests with. A probe against a
    connection nobody else uses would answer a question nobody asked.
    """
    target = registry if registry is not None else health_registry
    target.register(
        Dependency(
            name=POSTGRES,
            is_configured=lambda: settings.database_url is not None,
            probe=database.probe,
        )
    )
    target.register(
        Dependency(
            name=REDIS,
            is_configured=lambda: settings.redis_url is not None,
            probe=redis.probe,
        )
    )
    target.register(
        Dependency(
            name=OBJECT_STORAGE,
            is_configured=storage.is_configured,
            probe=storage.probe,
        )
    )


__all__ = [
    "NAMESPACE",
    "OBJECT_STORAGE",
    "POSTGRES",
    "REDIS",
    "Base",
    "Cache",
    "Database",
    "DueWork",
    "DueWorkRepository",
    "KeyRole",
    "ObjectStorage",
    "RedisConnection",
    "StoragePrefix",
    "UserScopedMixin",
    "content_addressed_key",
    "namespaced_key",
    "normalise_database_url",
    "register_dependencies",
    "sha256_digest",
]
