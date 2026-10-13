"""§6.4's workload limits: a costly action over its own hourly bound is a bare `429`.

Pure — the runtime the dependency reads is stubbed, so the wiring (which limiter, which
setting, which error) is checked without a broker.
"""

from __future__ import annotations

import uuid
from typing import cast

import pytest
from starlette.requests import Request

from eulen.accounts import dependencies, errors
from eulen.security.ratelimit import RateLimitDecision


class _LimiterStub:
    def __init__(self, allowed: bool) -> None:
        self._allowed = allowed

    async def check(self, *parts: str, limit: int, window: object) -> RateLimitDecision:
        return RateLimitDecision(allowed=self._allowed, count=limit + 1, limit=limit)


class _SettingsStub:
    export_rate_limit_per_hour = 1


class _RuntimeStub:
    def __init__(self, allowed: bool) -> None:
        self.limiter = _LimiterStub(allowed)
        self.settings = _SettingsStub()


class _PrincipalStub:
    user_id = uuid.uuid4()


def _install(monkeypatch: pytest.MonkeyPatch, *, allowed: bool) -> None:
    monkeypatch.setattr(dependencies, "runtime_of", lambda request: _RuntimeStub(allowed))


async def _enforce() -> None:
    await dependencies.enforce_workload_limit(
        cast(Request, None),
        cast("dependencies.Principal", _PrincipalStub()),
        action="export",
        setting="export_rate_limit_per_hour",
    )


async def test_an_action_within_its_limit_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, allowed=True)
    await _enforce()


async def test_an_action_over_its_limit_is_a_bare_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§6.4: an infrastructure control, so the refusal carries no copy — no student who
    could reach it reads it as a billing wall."""
    _install(monkeypatch, allowed=False)
    with pytest.raises(errors.ApiError) as refused:
        await _enforce()

    assert refused.value.code is errors.ErrorCode.RATE_LIMITED
    assert refused.value.copy is None
