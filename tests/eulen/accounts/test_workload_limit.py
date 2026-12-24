"""§6.4's workload limits: a costly action over its own hourly bound is a bare `429`.

Pure — the runtime the dependency reads is stubbed, so the wiring (which limiter, which
setting, which error, and what the refusal tells a client to do next) is checked without a
broker.
"""

from __future__ import annotations

import logging
import uuid
from typing import cast

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from config import Environment, load_settings
from eulen.accounts import dependencies, errors
from eulen.security.ratelimit import RateLimitDecision, RateLimiter
from tests.conftest import unreachable_limiter


class _LimiterStub:
    def __init__(self, allowed: bool, retry_after_seconds: float = 30.0) -> None:
        self._allowed = allowed
        self._retry_after = retry_after_seconds

    async def check(
        self, *parts: str, limit: int, window: object, label: str | None = None
    ) -> RateLimitDecision:
        return RateLimitDecision(
            allowed=self._allowed,
            count=limit + 1,
            limit=limit,
            retry_after_seconds=self._retry_after,
        )


class _SettingsStub:
    export_rate_limit_per_hour = 1


class _RuntimeStub:
    def __init__(self, limiter: _LimiterStub | RateLimiter) -> None:
        self.limiter = limiter
        self.settings = _SettingsStub()


class _PrincipalStub:
    user_id = uuid.uuid4()


def _install(monkeypatch: pytest.MonkeyPatch, limiter: _LimiterStub | RateLimiter) -> None:
    monkeypatch.setattr(dependencies, "runtime_of", lambda request: _RuntimeStub(limiter))


async def _enforce() -> None:
    await dependencies.enforce_workload_limit(
        cast(Request, None),
        cast("dependencies.Principal", _PrincipalStub()),
        action="export",
        setting="export_rate_limit_per_hour",
    )


async def test_an_action_within_its_limit_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _LimiterStub(allowed=True))
    await _enforce()


async def test_an_action_over_its_limit_is_a_bare_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§6.4: an infrastructure control, so the refusal carries no copy — no student who
    could reach it reads it as a billing wall."""
    _install(monkeypatch, _LimiterStub(allowed=False))
    with pytest.raises(errors.ApiError) as refused:
        await _enforce()

    assert refused.value.code is errors.ErrorCode.RATE_LIMITED
    assert refused.value.copy is None
    # A header is not copy: the refusal says when to come back, so a client is not left
    # guessing — the guess being a tight retry loop (§6.4).
    assert refused.value.headers == {"Retry-After": "30"}


async def test_an_action_is_served_uncounted_while_the_limiter_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Losing Redis loses an abuse control, not the product; the log says it was lost."""
    _install(monkeypatch, unreachable_limiter())

    with caplog.at_level(logging.WARNING):
        await _enforce()

    assert "The rate limiter is unreachable; the request is served uncounted" in caplog.messages


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0.0, "1"), (0.2, "1"), (3.0, "3"), (3.2, "4"), (3599.4, "3600")],
)
def test_a_refusal_states_a_whole_number_of_seconds(seconds: float, expected: str) -> None:
    """`Retry-After`'s delta form is whole seconds, and never `0`: a sub-second remainder means
    "come back now", which is the opposite of what the header is for."""
    assert errors.rate_limited(seconds).headers == {"Retry-After": expected}


def test_a_refusal_with_no_known_window_carries_no_header() -> None:
    assert errors.rate_limited().headers is None


def test_a_workload_limit_the_global_limiter_would_always_pre_empt_is_refused() -> None:
    """A limit above what the per-minute ceiling already admits in an hour can never fire, so
    the deployment would believe it had a bound it did not (§6.4)."""
    settings = load_settings(Environment.TEST)
    payload = settings.model_dump()
    setting = "export_rate_limit_per_hour"
    payload[setting] = int(payload["rate_limit_per_user_per_minute"]) * 60 + 1

    with pytest.raises(ValidationError, match=setting):
        type(settings).model_validate(payload)


def test_the_defaulted_workload_limits_can_all_bind() -> None:
    settings = load_settings(Environment.TEST)

    ceiling = settings.rate_limit_per_user_per_minute * 60
    assert 0 < settings.export_rate_limit_per_hour <= ceiling
    assert 0 < settings.reference_import_rate_limit_per_hour <= ceiling
    assert 0 < settings.library_upload_rate_limit_per_hour <= ceiling
