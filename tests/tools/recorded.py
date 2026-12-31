"""Recorded provider and model responses for the evaluation tools (§29.3).

§29.3 exercises the academic source stack, the search providers and the inference provider
against recorded fixtures in CI. The evaluation tools drive exactly those vendors — they
exist to measure them — so their network halves are tested the same way: every request is
answered in-process by a transport that returns the vendor's own response shape, and nothing
leaves the machine. **What these tests prove is the harness** — that a tool asks, pools,
grades, records and writes what it says it does — never a vendor's behaviour: the committed
evidence is what measured the vendors, and it is checked separately by reproduction.

The payloads are the ones `tests/eulen/knowledge/external/test_providers.py` already records
for each provider, so a provider's shape is written down once.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI

from tests.eulen.inference.conftest import completion_payload
from tests.eulen.knowledge.external.test_core_and_semanticscholar import (
    CORE_WORK,
    S2_PAPER,
)
from tests.eulen.knowledge.external.test_providers import (
    ARXIV_ATOM,
    DOAJ_ARTICLE,
    OPENALEX_WORK,
    PMC_XML,
)

CROSSREF_ITEM: dict[str, Any] = {
    "DOI": "10.1000/crossref.1",
    "title": ["A Crossref paper on photosynthesis"],
    "abstract": "<jats:p>Chloroplasts convert light into chemical energy.</jats:p>",
    "URL": "https://doi.org/10.1000/crossref.1",
    "issued": {"date-parts": [[2021, 5, 1]]},
    "is-referenced-by-count": 12,
}

CROSSREF_RETRACTED: dict[str, Any] = {
    "DOI": "10.1000/crossref.withdrawn",
    "updated-by": [{"type": "retraction"}],
}
"""A retracted work with no abstract, which a search reports and which is no candidate."""

SPRINGER_RECORD: dict[str, Any] = {
    "title": "A Springer paper",
    "abstract": "An open-access abstract about biology.",
    "doi": "10.1007/s00000-024-1",
    "publicationDate": "2024-03-01",
}


@dataclass(slots=True)
class RecordedWeb:
    """The academic providers, answered by host, recording every request.

    `refuse` names hosts that answer an error status instead — how a test reaches a tool's
    handling of a provider that is down, blocked or out of quota.
    """

    refuse: dict[str, int] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)
    extra: dict[str, Callable[[httpx2.Request], httpx2.Response]] = field(default_factory=dict)

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        host = request.url.host
        if host in self.refuse:
            return httpx2.Response(self.refuse[host], json={"error": "refused"})
        if host in self.extra:
            return self.extra[host](request)
        path = request.url.path
        if host == "api.openalex.org":
            return httpx2.Response(200, json={"results": [OPENALEX_WORK]})
        if host == "doaj.org":
            return httpx2.Response(200, json={"results": [DOAJ_ARTICLE]})
        if host == "api.crossref.org":
            return httpx2.Response(200, json={"message": {"items": [CROSSREF_ITEM]}})
        if host == "eutils.ncbi.nlm.nih.gov" and path.endswith("esearch.fcgi"):
            return httpx2.Response(200, json={"esearchresult": {"idlist": ["123456"]}})
        if host == "eutils.ncbi.nlm.nih.gov":
            return httpx2.Response(200, text=PMC_XML)
        if host == "export.arxiv.org":
            return httpx2.Response(200, text=ARXIV_ATOM)
        if host == "api.springernature.com":
            return httpx2.Response(200, json={"records": [SPRINGER_RECORD]})
        if host == "api.core.ac.uk":
            return httpx2.Response(200, json={"results": [CORE_WORK]})
        if host == "api.semanticscholar.org":
            return httpx2.Response(200, json={"data": [S2_PAPER]})
        return httpx2.Response(404, json={"error": f"no recording for {host}{path}"})

    def client(self, **options: Any) -> httpx2.AsyncClient:
        """A client over these recordings, keeping the caller's headers, timeout and hooks."""
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.respond), **options)

    def hosts(self) -> list[str]:
        return [request.url.host for request in self.requests]


@dataclass(slots=True)
class RecordedModel:
    """An OpenAI-compatible completion endpoint answering from a script, recording requests.

    `answer` builds each reply from the request body, so a grader can be answered with a
    grade per item it was actually shown.
    """

    answer: Callable[[dict[str, Any]], str]
    requests: list[dict[str, Any]] = field(default_factory=list)
    failures: int = 0
    """How many requests, from the first, the route answers `503` — a provider outage."""

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content)
        self.requests.append(body)
        if len(self.requests) <= self.failures:
            return httpx2.Response(503, json={"error": {"message": "unavailable"}})
        return httpx2.Response(
            200,
            json=completion_payload(
                content=self.answer(body), prompt_tokens=400, completion_tokens=40
            ),
        )

    def http_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.respond))

    def client(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="recorded",
            base_url="https://inference.recorded/v1",
            http_client=self.http_client(),
            max_retries=0,
        )


def install(
    monkeypatch: pytest.MonkeyPatch, web: RecordedWeb, model: RecordedModel | None = None
) -> None:
    """Answer every client a tool builds through `tools.clients` from these recordings."""
    from tools import clients

    monkeypatch.setattr(clients, "web", web.client)
    if model is not None:
        monkeypatch.setattr(clients, "model", lambda settings: model.client())
