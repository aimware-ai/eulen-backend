"""The in-process collector that stands in for Tinybird during a measurement (§25.2).

What it must never do is lose a row quietly. A refused request is a number of *cost rows* the
measurement did not see, and the measurement fails closed on that number, so the counter is
in rows — a request count would say a batch was refused without saying how much was lost.
"""

from __future__ import annotations

import httpx2

from eulen.accounts.events.tinybird import EVENTS_PATH
from tools.collector import COLLECTOR_TOKEN, Collector


async def test_the_rows_a_stream_sends_are_held() -> None:
    with Collector() as collector:
        async with httpx2.AsyncClient() as client:
            response = await client.post(
                f"{collector.url}{EVENTS_PATH}",
                content=b'{"call":1}\n{"call":2}\n',
                headers={"Authorization": f"Bearer {COLLECTOR_TOKEN}"},
            )

        assert response.status_code == 202
        assert collector.rows == [{"call": 1}, {"call": 2}]
        assert collector.refused_rows == 0


async def test_a_wrong_credential_is_refused_and_its_rows_counted() -> None:
    with Collector() as collector:
        async with httpx2.AsyncClient() as client:
            response = await client.post(
                f"{collector.url}{EVENTS_PATH}",
                content=b'{"call":1}\n{"call":2}\n{"call":3}\n',
                headers={"Authorization": "Bearer not-the-collector"},
            )

        assert response.status_code == 401
        assert collector.rows == []
        assert collector.refused == 1
        assert collector.refused_rows == 3


async def test_an_unrecognised_path_is_refused() -> None:
    with Collector() as collector:
        async with httpx2.AsyncClient() as client:
            response = await client.post(
                f"{collector.url}/v0/something-else",
                content=b'{"call":1}\n',
                headers={"Authorization": f"Bearer {COLLECTOR_TOKEN}"},
            )

        assert response.status_code == 404
        assert collector.refused_rows == 1


async def test_a_body_with_an_unreadable_line_is_refused_whole() -> None:
    """Half-storing it would leave the collector and the client disagreeing about what
    arrived, which is the one thing a measurement cannot afford."""
    with Collector() as collector:
        async with httpx2.AsyncClient() as client:
            response = await client.post(
                f"{collector.url}{EVENTS_PATH}",
                content=b'{"call":1}\nnot json\n',
                headers={"Authorization": f"Bearer {COLLECTOR_TOKEN}"},
            )

        assert response.status_code == 400
        assert collector.rows == []
        assert collector.refused_rows == 2
