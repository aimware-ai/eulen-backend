"""The `api` process: it boots with nothing configured, and mounts only what it owns."""

from __future__ import annotations

import logging

from fastapi.testclient import TestClient

from config import Environment, load_settings
from eulen.main import API_VERSION, create_app


def test_the_service_boots_with_no_external_services_configured() -> None:
    """Phase 1 verification, end to end: a fresh checkout serves without configuration."""
    with TestClient(create_app(load_settings(Environment.LOCAL))) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health/ready").status_code == 200

    logging.getLogger().handlers.clear()


def test_creating_the_app_configures_observability() -> None:
    """Nothing built afterwards can emit through Python's default handler (§25.1)."""
    logging.getLogger().handlers.clear()

    create_app(load_settings(Environment.LOCAL))

    installed = [h.get_name() for h in logging.getLogger().handlers]
    assert "eulen-json" in installed

    logging.getLogger().handlers.clear()


def test_exactly_the_routes_of_the_phases_so_far_are_mounted(client: TestClient) -> None:
    """§26's `/v1` surface arrives one phase at a time, and each phase mounts its own.

    Asserted as an exact set rather than a subset: a route that appears without a phase
    deciding to mount it is the same defect as a missing one, and `PUBLIC_PATHS` makes
    an unnoticed route a security question rather than a cosmetic one (§5.3).
    """
    paths = set(client.get("/openapi.json").json()["paths"])

    assert paths == {
        # Platform probes, outside `/v1` because a load balancer is not a client (§25.5).
        "/health",
        "/health/ready",
        # Phase 3 — §26.2's Session area (§5.3–§5.6, §4.6).
        "/v1/me",
        "/v1/me/profile",
        "/v1/me/preferences",
    }


def test_the_openapi_document_is_generated(client: TestClient) -> None:
    document = client.get("/openapi.json").json()

    assert document["info"]["title"] == "Eulen"
    assert document["info"]["version"] == API_VERSION


def test_no_endpoint_discloses_the_model_or_the_provider(client: TestClient) -> None:
    """§1, §26.3: one model, no selector, and no "powered by" line anywhere."""
    document = client.get("/openapi.json").text.lower()

    for term in ("deepseek", "deepinfra", "supabase", "openai"):
        assert term not in document
