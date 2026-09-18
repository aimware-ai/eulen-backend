"""The retrieval layer's assembly, and where Eulen's outbound limits are decided (§21.4, §32.11).

A small file with a narrow purpose: the *sources* of Eulen's outbound politeness must be
configuration read through one constructor, because §33.1 item 7's harness and the request
path both have to agree about them. A harness that rebuilt the throttle from the same settings
but differently would be measuring itself, and the divergence would never announce itself.
"""

from __future__ import annotations

from datetime import timedelta

from config import Environment, load_settings
from eulen.data.redis import RedisConnection
from eulen.knowledge.external.throttle import HOST_FETCH_BURST
from eulen.knowledge.runtime import build_fetch_policy, build_host_throttle


def unconfigured() -> RedisConnection:
    """A connection that never reaches a server — construction is lazy, and this file is not
    about the broker."""
    return RedisConnection(load_settings(Environment.TEST).model_copy(update={"redis_url": None}))


def test_the_host_throttle_is_built_from_configuration() -> None:
    """**One constructor, so the harness cannot drift from the product.**

    §33.1 item 7's harness calls this same function, which is what makes the count of
    throttled fetches it reports a fact about Eulen rather than about a benchmark.
    """
    settings = load_settings(Environment.TEST).model_copy(
        update={"fetch_host_requests_per_minute": 7, "fetch_host_penalty_seconds": 12.0}
    )

    throttle = build_host_throttle(settings, unconfigured())

    assert throttle._requests_per_minute == 7
    assert throttle._burst == min(7, HOST_FETCH_BURST)
    assert throttle._penalty == timedelta(seconds=12.0)


def test_a_host_limit_below_the_burst_is_capped_rather_than_exempt() -> None:
    """The capacity never exceeds the configured figure, so a deployment that sets a limit
    below one turn's own leg of the descent throttles itself instead of being quietly
    allowed a larger burst than it asked for."""
    settings = load_settings(Environment.TEST).model_copy(
        update={"fetch_host_requests_per_minute": 2}
    )

    assert build_host_throttle(settings, unconfigured())._burst == 2


def test_the_fetch_policy_is_built_from_configuration() -> None:
    """§21.4's identification and bounds, read once and shared by every rung."""
    settings = load_settings(Environment.TEST).model_copy(
        update={
            "fetch_user_agent": "TestBot/1.0 (+https://example.test/bot)",
            "fetch_timeout_seconds": 3.5,
        }
    )

    policy = build_fetch_policy(settings)

    assert policy.user_agent.startswith("TestBot")
    assert policy.timeout_seconds == 3.5
