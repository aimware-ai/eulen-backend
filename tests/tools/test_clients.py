"""The one place the evaluation tools build their network clients."""

from __future__ import annotations

import httpx2

from config.base import AppSettings
from tools import clients


async def test_the_web_client_carries_the_callers_options() -> None:
    async with clients.web(headers={"User-Agent": "EulenBot/1.0"}, timeout=12.0) as client:
        assert isinstance(client, httpx2.AsyncClient)
        assert client.headers["User-Agent"] == "EulenBot/1.0"
        assert client.timeout.read == 12.0


async def test_the_model_client_is_the_deployments_route(settings: AppSettings) -> None:
    configured = settings.model_copy(
        update={
            "inference_api_key": "route-key",
            "inference_base_url": "https://inference.example/v1",
        }
    )
    client = clients.model(configured)
    try:
        assert client.api_key == "route-key"
        assert str(client.base_url) == "https://inference.example/v1/"
    finally:
        await client.close()
