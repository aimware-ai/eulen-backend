"""§21.7's body bound, exercised against the real application (numbat F4).

The real routes, the real middleware, and nothing configured — every cap here is enforced at
the ASGI layer, on the stream, which is exactly why these tests need no Postgres: an
oversized body is refused before anything that would want a database is reached. The three
populations differ by two orders of magnitude, so each is pinned at its own boundary — the
webhook at 1 MiB, the signed internal surfaces at 256 KiB, and the ordinary API at 16 MiB —
and each pair of assertions is about *which* cap answered, not just that one did.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from config import Environment, load_settings
from eulen.main import create_app
from eulen.security.body_limit import (
    ACCOUNT_EMAIL_BODY_BYTES,
    INTERNAL_BODY_BYTES,
    MAX_BODY_BYTES,
    WEBHOOK_BODY_BYTES,
    BodyLimitMiddleware,
)


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The application the deployment builds, with its lifespan run and nothing configured.

    `with TestClient(...)` runs startup, whose clients connect lazily, so this boots the way
    `test_main.py` boots it. The handler cleanup mirrors that module's: `create_app`
    configures the root logger, and a suite that leaves it configured changes what every
    later test's logging does.
    """
    logging.getLogger().handlers.clear()
    with TestClient(create_app(load_settings(Environment.LOCAL))) as client:
        yield client
    logging.getLogger().handlers.clear()


# ------------------------------------------------------------- the webhook (1 MiB) ---


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (WEBHOOK_BODY_BYTES - 1, 503),
        (WEBHOOK_BODY_BYTES, 503),
        (WEBHOOK_BODY_BYTES + 1, 413),
    ],
    ids=["one byte under", "exactly at", "one byte over"],
)
def test_the_webhook_bound_is_exact(client: TestClient, size: int, expected: int) -> None:
    """**The unauthenticated path, and the reason this module exists.** The whole body is
    buffered before the signature over it is verified, so the cap has to be decided before
    the read — and underneath the cap, the route's own answer is what comes back. With no
    signing secret configured that answer is the honest `503`: this process refuses to trust
    a webhook it cannot verify rather than accepting an unverified write to entitlements.
    """
    response = client.post("/webhooks/stripe", content=b"x" * size)

    assert response.status_code == expected


@pytest.mark.parametrize(
    ("size", "expected"),
    [(WEBHOOK_BODY_BYTES, 404), (WEBHOOK_BODY_BYTES + 1, 413)],
    ids=["exactly at", "one byte over"],
)
def test_the_other_processors_webhook_has_the_same_bound(
    client: TestClient, size: int, expected: int
) -> None:
    """Dodo Payments' path is as unauthenticated as Stripe's and buffers its body for the same
    reason, so it carries the same cap whichever processor is in use. Underneath it the
    route's own answer comes back, which in this profile — Stripe in use — is `404`."""
    response = client.post("/webhooks/dodo", content=b"x" * size)

    assert response.status_code == expected


# --------------------------------------------- the account-email hook (64 KiB, §32.115) ---


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (ACCOUNT_EMAIL_BODY_BYTES, 503),
        (ACCOUNT_EMAIL_BODY_BYTES + 1, 413),
    ],
    ids=["exactly at", "one byte over"],
)
def test_the_account_email_hook_bound_is_exact(
    client: TestClient, size: int, expected: int
) -> None:
    """The identity provider's hook buffers its body before verifying the signature over it, so
    its cap is decided first; under it, an unconfigured hook's own answer is the honest `503`."""
    response = client.post("/webhooks/account-email", content=b"x" * size)

    assert response.status_code == expected


# ------------------------------------------------------- the internal surfaces (256 KiB) ---


def test_an_oversized_internal_request_is_refused_before_its_signature_is_checked(
    client: TestClient,
) -> None:
    """**The cap runs before the authentication it protects.** `require_operator` reads
    the raw bytes first by design — the signature covers them — so a bound that ran after
    the read would be no bound at all. One byte over is refused, and the caller learns
    nothing about the surface beyond that.
    """
    response = client.post(
        "/internal/v1/exports/accounts", content=b"x" * (INTERNAL_BODY_BYTES + 1)
    )

    assert response.status_code == 413


def test_an_internal_request_within_its_bound_is_answered_by_the_signature_check(
    client: TestClient,
) -> None:
    """The other side: under the cap the body is read, the signature check runs, and its
    refusal — a bare `401`, the surface's own vocabulary — is the answer. Nothing about the
    size was the reason."""
    response = client.post("/internal/v1/exports/accounts", content=b"{}")

    assert response.status_code == 401


# ------------------------------------------------------------ the ordinary API (16 MiB) ---


def test_a_body_over_the_internal_bound_is_not_capped_on_the_ordinary_api(
    client: TestClient,
) -> None:
    """**The tight cap is a property of the prefix, not of the process.** A quarter of a
    megabyte is oversized for `/internal/*` and an ordinary request for the product surface;
    here it reaches the route, whose answer is about the missing token and not the size.
    """
    response = client.post("/v1/threads", content=b"x" * (INTERNAL_BODY_BYTES + 1))

    assert response.status_code == 401


def test_an_oversized_body_is_refused_on_the_ordinary_api_too(client: TestClient) -> None:
    """The default still bounds everything: the largest declared request any model in
    `eulen/` can build is roughly half this, and one byte over it is answered `413` at the
    door — before the route, its dependencies, or any parse of what the body claims to be.
    """
    response = client.post("/v1/threads", content=b"x" * (MAX_BODY_BYTES + 1))

    assert response.status_code == 413


def test_the_transport_refusal_is_the_plain_413_the_contract_promises(client: TestClient) -> None:
    """The refusal's shape, pinned deliberately (the 413's contract-verification pass): a body
    the transport refuses is answered by Starlette's plain `413`, not the application's error
    envelope — the same carve-out FastAPI's validation `422` and Starlette's CORS `400` already
    sit in, and the shape `security/__init__.py` requires of this package, which must never
    decide what a student is told. A client's typed recovery for a body it sent is the
    application's own `413` codes (`context_too_large`, `attachment_too_large`); this bound
    precedes those refusals and never replaces them. See `security/body_limit.py`.
    """
    response = client.post("/v1/threads", content=b"x" * (MAX_BODY_BYTES + 1))

    assert response.status_code == 413
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "Content Too Large"
    assert '"error"' not in response.text


def test_an_oversized_body_with_no_declared_length_is_cut_off_mid_stream(
    client: TestClient,
) -> None:
    """A body that declares no length is counted as it arrives rather than trusted: the cap
    is enforced on the stream, so a chunked request is no way around it. Each chunk is
    ordinary-sized; together they are not.
    """
    chunks = iter([b"x" * (INTERNAL_BODY_BYTES // 2)] * 3)

    response = client.post("/internal/v1/exports/accounts", content=chunks)

    assert response.status_code == 413


# ------------------------------------------------------------------- the path rule itself ---


def test_the_internal_prefix_is_a_boundary_and_not_a_substring() -> None:
    """`/internal/` matches `/internal/v1/…` and must not match `/internalised/…` — a
    substring test would tighten a path that has nothing to do with the signed surfaces, and
    the separator in the prefix is what makes the rule a boundary.
    """
    inner = FastAPI()
    seen: list[int] = []

    @inner.post("/internal/v1/thing")
    @inner.post("/internalised/thing")
    async def read(request: Request) -> dict[str, int]:
        seen.append(len(await request.body()))
        return {"bytes": seen[-1]}

    inner.add_middleware(BodyLimitMiddleware)
    client = TestClient(inner)
    oversized = b"x" * (INTERNAL_BODY_BYTES + 1)

    refused = client.post("/internal/v1/thing", content=oversized)
    admitted = client.post("/internalised/thing", content=oversized)

    assert refused.status_code == 413
    assert admitted.status_code == 200
    assert seen == [INTERNAL_BODY_BYTES + 1]
