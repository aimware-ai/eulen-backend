"""The correlation id: scoping, isolation, and the HTTP boundary (§25.1)."""

from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.types import Message, Receive, Scope, Send

from eulen.observability.correlation import (
    CORRELATION_ID_HEADER,
    correlation_scope,
    current_correlation_id,
    new_correlation_id,
)
from eulen.observability.middleware import CorrelationIdMiddleware


def test_no_id_is_bound_outside_a_scope() -> None:
    assert current_correlation_id() is None


def test_a_scope_binds_and_restores() -> None:
    with correlation_scope("outer"):
        assert current_correlation_id() == "outer"
    assert current_correlation_id() is None


def test_a_scope_mints_an_id_when_none_is_given() -> None:
    with correlation_scope() as value:
        assert current_correlation_id() == value
        assert value


def test_nesting_restores_the_outer_value() -> None:
    """A worker job processing several items under one outer id must not clobber it."""
    with correlation_scope("outer"):
        with correlation_scope("inner"):
            assert current_correlation_id() == "inner"
        assert current_correlation_id() == "outer"


def test_minted_ids_are_distinct() -> None:
    assert new_correlation_id() != new_correlation_id()


async def test_concurrent_tasks_do_not_see_each_others_ids() -> None:
    """Two turns handled concurrently by one process each keep their own id."""
    observed: dict[str, str | None] = {}

    async def unit_of_work(name: str) -> None:
        with correlation_scope(name):
            await asyncio.sleep(0)
            observed[name] = current_correlation_id()

    await asyncio.gather(unit_of_work("first"), unit_of_work("second"))

    assert observed == {"first": "first", "second": "second"}


async def test_the_id_survives_an_await() -> None:
    with correlation_scope("bound"):
        await asyncio.sleep(0)
        assert current_correlation_id() == "bound"


# ------------------------------------------------------------------ HTTP boundary ---


async def test_a_caller_who_goes_while_sending_is_not_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def reading(scope: Scope, receive: Receive, send: Send) -> None:
        await Request(scope, receive).body()

    async def gone() -> Message:
        return {"type": "http.disconnect"}

    async def nobody(message: Message) -> None:
        raise AssertionError(message)

    caplog.set_level(logging.INFO)
    scope: Scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    await CorrelationIdMiddleware(reading)(scope, gone, nobody)
    [record] = caplog.records
    assert record.levelno == logging.INFO
    assert record.exc_info is None


def test_every_response_carries_an_id(client: TestClient) -> None:
    assert client.get("/health").headers[CORRELATION_ID_HEADER]


def test_each_request_gets_its_own_id(client: TestClient) -> None:
    first = client.get("/health").headers[CORRELATION_ID_HEADER]
    second = client.get("/health").headers[CORRELATION_ID_HEADER]
    assert first != second


def test_an_inbound_id_is_not_honoured(client: TestClient) -> None:
    """A caller must not get to choose what Eulen's logs are keyed on."""
    supplied = "caller-chosen-value"

    response = client.get("/health", headers={CORRELATION_ID_HEADER: supplied})

    assert response.headers[CORRELATION_ID_HEADER] != supplied


def test_the_binding_does_not_leak_past_the_request(client: TestClient) -> None:
    client.get("/health")
    assert current_correlation_id() is None
