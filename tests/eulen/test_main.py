"""The `api` process: it boots with nothing configured, and mounts only what it owns."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from config import Environment, load_settings
from config.production import PROCESSOR_SECRETS, REQUIRED_IN_PRODUCTION
from eulen.inference.client import (
    CostCeilingReachedError,
    CredentialError,
    FreeAllowanceSpentError,
    InferenceError,
    ProviderServerError,
    ProviderTimeoutError,
)
from eulen.main import API_VERSION, create_app
from eulen.observability.correlation import CORRELATION_ID_HEADER, current_correlation_id
from eulen.security.headers import DOCUMENTATION_PATHS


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
        # The Eulen Kit (§16.7): the surface programs use with a key, and the keys a person manages.
        "/kit/v1/chat/completions",
        "/kit/v1/files",
        "/kit/v1/files/{identifier}",
        "/kit/v1/messages",
        "/kit/v1/messages/count_tokens",
        "/kit/v1/models",
        "/kit/v1/models/{model}",
        "/kit/v1/responses",
        "/kit/v1/responses/{response_id}",
        "/kit/v1/responses/{response_id}/cancel",
        "/kit/v1/responses/{response_id}/input_items",
        "/kit/v1/skills",
        "/v1/kit/keys",
        "/v1/kit/keys/{key_id}",
        "/v1/kit/usage",
        # Phase 3 — §26.2's Session area (§5.3–§5.6, §4.6).
        "/v1/me",
        "/v1/me/profile",
        "/v1/me/preferences",
        # What the account agreed to, recorded (§5.7).
        "/v1/me/consent",
        # §26.2's Catalogue area: the profile's lists and the courses (§32.127).
        "/v1/catalogue/countries",
        "/v1/catalogue/universities",
        "/v1/catalogue/universities/{university_id}/majors",
        "/v1/courses",
        "/v1/courses/mine",
        "/v1/courses/{course_id}",
        # The person's own exam dates, on every plan (§32.130).
        "/v1/exams",
        "/v1/exams/calendar.ics",
        "/v1/exams/{exam_id}",
        # Phase 4 — §26.2's Capabilities, Usage & billing, and Institutional admin areas
        # (§18.8, §19.2, §19.3, §19.6).
        "/v1/capabilities",
        "/v1/plans",
        "/v1/usage",
        "/v1/billing/checkout",
        "/v1/billing/portal",
        "/v1/billing/overage",
        "/v1/billing/redeem-key",
        # §19.6's personal-card fallback: the terms, the consent, and its withdrawal (§32.101).
        "/v1/billing/seat-fallback",
        "/v1/institution/seats",
        "/v1/institution/usage",
        # §19.6's student list as a file, each download audited (2026-12-12).
        "/v1/institution/usage/export",
        # Phase 6 — §26.2's Conversation and Memory areas (§7, §8, §11.4).
        "/v1/threads",
        "/v1/threads/{thread_id}",
        # Archiving's undo (§26.2).
        "/v1/threads/{thread_id}/restore",
        # Finding a thread again: the student's own, by title or by what was said (§7.3).
        "/v1/threads/search",
        "/v1/threads/{thread_id}/messages",
        "/v1/messages/{message_id}",
        # Deleting's undo (§7.4).
        "/v1/messages/{message_id}/restore",
        "/v1/messages/{message_id}/regenerate",
        # The reader's own rating of an answer (§7.10).
        "/v1/messages/{message_id}/feedback",
        "/v1/generations/{generation_id}/stream",
        "/v1/generations/{generation_id}/cancel",
        # §7.9's turn queue: a submission, and a thread's live activity.
        "/v1/turn-requests/{request_id}",
        "/v1/threads/{thread_id}/activity",
        "/v1/events",
        "/v1/memories",
        "/v1/memories/{memory_id}",
        # Phase 9 — §26.2's Attachments area, and the registry that makes it have no
        # rejection state (§7.6).
        "/v1/capabilities/attachments",
        "/v1/attachments",
        "/v1/attachments/{attachment_id}",
        # Ingestion's read surface: a scholarly PDF's reference list, and the rendered page
        # behind a verified citation (§6.2). The Library item's list is under Phase 11 below.
        "/v1/attachments/{attachment_id}/references",
        "/v1/citations/{citation_id}/page",
        # Phase 10 — §26.2's Deep Research, Council, Agent tasks and Skills areas
        # (§12–§15). Study groups have no row of their own in §26.2's table; their
        # routes are this document's own answer, per §16.5's implementation-phase remit.
        "/v1/threads/{thread_id}/deep-research",
        "/v1/deep-research/{run_id}",
        "/v1/deep-research/{run_id}/cancel",
        "/v1/deep-research/{run_id}/stream",
        "/v1/deep-research/{run_id}/trail",
        # Council is a mode of Chat (founder, 2026-12-15): asked in a thread, read by its session.
        "/v1/threads/{thread_id}/council",
        "/v1/council/sessions/{session_id}",
        "/v1/council/sessions/{session_id}/cancel",
        "/v1/council/sessions/{session_id}/stream",
        "/v1/council/sessions/{session_id}/trail",
        "/v1/tasks",
        "/v1/tasks/{task_id}",
        "/v1/tasks/{task_id}/runs",
        # The task limit, what the caller holds of it, and one monitoring check's cost —
        # before a task exists (frontend-driven enhancement, 2026-12-09).
        "/v1/capabilities/tasks",
        "/v1/skills",
        "/v1/skills/match",
        "/v1/study-groups",
        "/v1/study-groups/{group_id}",
        "/v1/study-groups/{group_id}/invites",
        "/v1/study-groups/{group_id}/invites/{invite_id}",
        # Seeing what an invite is to before joining — the token in the body, never the URL.
        "/v1/study-groups/invites/preview",
        "/v1/study-groups/join",
        "/v1/study-groups/{group_id}/members",
        "/v1/study-groups/{group_id}/members/{user_id}",
        "/v1/study-groups/{group_id}/threads",
        "/v1/study-groups/{group_id}/threads/{thread_id}",
        "/v1/study-groups/{group_id}/card-sets",
        "/v1/study-groups/{group_id}/card-sets/{card_set_id}",
        "/v1/study-groups/{group_id}/card-sets/{card_set_id}/cards",
        "/v1/study-groups/{group_id}/card-sets/{card_set_id}/copy",
        "/v1/card-sets/{card_set_id}/study-groups",
        "/v1/study-groups/{group_id}/reports",
        "/v1/study-groups/{group_id}/reports/{report_id}/dismiss",
        # Phase 11 — §26.2's Library, Writer, cards and export areas (§16.1–§16.4).
        "/v1/library/items",
        "/v1/library/items/upload",
        "/v1/library/items/{item_id}",
        "/v1/library/items/{item_id}/references",
        # §32.135 — an item put in one more course, or taken out of one.
        "/v1/library/items/{item_id}/courses/{course_id}",
        "/v1/library/items/bookmark",
        "/v1/library/items/pin",
        # §16.1 — a removed item's undo, and the tags the Library's items carry.
        "/v1/library/items/{item_id}/restore",
        "/v1/library/tags",
        # The student's own file a verified citation quotes, to read it at the passage (§6.2).
        "/v1/citations/{citation_id}/source",
        # The reader: a passage selected in the student's own file saved to the Library, and the
        # page they were last on in each of their files, on either door (§16.1).
        "/v1/library/items/passage",
        # §32.137 — a reference looked up by its DOI or address, added, and corrected.
        "/v1/references/lookup",
        "/v1/library/items/reference",
        "/v1/library/items/{item_id}/reference",
        "/v1/library/items/{item_id}/position",
        "/v1/attachments/{attachment_id}/position",
        # §16.1's bounds a client validates against before it asks: tags, notes, titles and
        # queries, EndNote's file limits, and the storage allowance with what is used of it.
        "/v1/capabilities/library",
        "/v1/documents",
        "/v1/documents/from-message",
        "/v1/documents/removed",
        "/v1/documents/{document_id}/copy",
        "/v1/documents/{document_id}/feedback",
        "/v1/references/citations",
        "/v1/library/removed",
        "/v1/library/items/{item_id}/transcript",
        "/v1/documents/{document_id}",
        "/v1/documents/{document_id}/drafts",
        "/v1/documents/{document_id}/revisions",
        # §16.2's optimistic concurrency and history inspection: one revision, and its diff.
        "/v1/documents/{document_id}/revisions/{revision_id}",
        "/v1/documents/{document_id}/revisions/{revision_id}/diff",
        "/v1/documents/{document_id}/revisions/{revision_id}/revert",
        # §16.2's review before a change lands: Eulen's proposals, accepted or discarded, and
        # the undo of a delete.
        "/v1/documents/{document_id}/proposals",
        "/v1/documents/{document_id}/proposals/{proposal_id}/accept",
        "/v1/documents/{document_id}/proposals/{proposal_id}/discard",
        "/v1/documents/{document_id}/restore",
        # §16.4.1's diagram contract and preview — every client's Mermaid and every chart.
        "/v1/capabilities/diagrams",
        "/v1/diagrams/preview",
        "/v1/card-sets",
        "/v1/card-sets/generate",
        "/v1/card-sets/{card_set_id}",
        "/v1/card-sets/{card_set_id}/cards",
        # §16.3's review surface: one pass through a set, and the history of passes.
        "/v1/card-sets/{card_set_id}/attempts",
        "/v1/card-sets/{card_set_id}/attempts/{attempt_id}",
        # §16.3's schedule: one answer checked without recording it, and the due cards across
        # every set with the review that saves them.
        "/v1/card-sets/{card_set_id}/cards/{card_id}",
        "/v1/card-sets/{card_set_id}/cards/{card_id}/check",
        "/v1/card-reviews/due",
        "/v1/card-reviews/exam/{exam_id}",
        "/v1/card-reviews/missed",
        "/v1/card-reviews/session",
        # §32.138 — what a conversation showed the student does not know yet: found, and kept.
        "/v1/threads/{thread_id}/missed/review",
        "/v1/threads/{thread_id}/missed",
        "/v1/card-reviews",
        "/v1/exports",
        "/v1/exports/{export_id}",
        "/v1/exports/{export_id}/regenerate",
        # §16.1's sync-status surface: a sync runs on a worker, so what it last did is a read.
        "/v1/reference-managers",
        "/v1/reference-managers/zotero/connect",
        "/v1/reference-managers/zotero/callback",
        "/v1/reference-managers/mendeley/connect",
        "/v1/reference-managers/mendeley/callback",
        "/v1/reference-managers/{vendor}/sync",
        "/v1/reference-managers/endnote/import",
        "/v1/reference-managers/{vendor}",
        # §16.1 — a single-page client finishes the OAuth round trip itself, and reads how an
        # EndNote file import ended.
        "/v1/reference-managers/{vendor}/complete",
        "/v1/reference-managers/endnote/imports/{import_id}",
        # Phase 12 — §26.2's Dashboard and Notifications areas (§17.1, §17.4). The
        # notification-preference routes have no row of their own in §26.2's table; they
        # are what §17.4's "each category independently toggleable" needs, mounted inside
        # the Notifications area rather than as a surface of their own.
        "/v1/dashboard",
        # §32.142 — every recap the student has, latest week first (§17.3).
        "/v1/recaps",
        # The courses a student has worked on (§32.131), and where they were reading in one
        # (§32.134).
        "/v1/courses/{course_id}/reading-position",
        "/v1/course-activity",
        "/v1/notifications",
        "/v1/notifications/preferences",
        # The notification centre: the badge, and "mark read through what I saw".
        "/v1/notifications/unread-count",
        "/v1/notifications/read",
        "/v1/notifications/{notification_id}",
        # D28 — the announcements an account is shown, and its dismissal of one.
        "/v1/announcements",
        "/v1/announcements/{announcement_id}/dismissal",
        # §16.6 — the people in a study group: their pictures, and their presence.
        "/v1/capabilities/pictures",
        "/v1/me/picture",
        "/v1/pictures/{picture_id}",
        "/v1/me/presence",
        "/v1/presence",
        "/v1/presence/stream",
        "/v1/presence/activity",
    }


def test_the_machine_only_surfaces_stay_out_of_the_published_schema(
    client: TestClient,
) -> None:
    """The payment webhooks and the administrative surface are mounted and undocumented.

    Neither is product API: a webhook takes its processor's body shape and no bearer token,
    and the administrative endpoints are an operator's tooling reached by signed request
    outside `/v1` (§19.2, §19.6). Publishing either in the schema would advertise a route
    no client should ever call — so they are asserted *absent* from the document and
    present on the application.
    """
    documented = set(client.get("/openapi.json").json()["paths"])
    for path in (
        "/webhooks/stripe",
        "/webhooks/dodo",
        "/webhooks/account-email",
        "/internal/v1/admin/institutions",
        # Phase 12: §23.4's reconciliation counterpart and §25.4's account export. Neither
        # is product API either — one is Track A's, one is an operator's.
        "/internal/v1/events",
        "/internal/v1/exports/accounts",
        # D28: the announcement operations of the administrative surface.
        "/internal/v1/admin/announcements",
    ):
        assert path not in documented

    # Mounted, though: each answers its own refusal rather than a `404`. The webhook has
    # no signing secret in this profile, so it is honestly unavailable (§32.44); the
    # administrative endpoints have no signature on the request, so they are refused
    # (§19.6, §23.4, §25.4).
    assert client.post("/webhooks/stripe", content=b"{}").status_code == 503
    # The other processor's path answers nothing while Stripe is the one in use (§19.1);
    # `billing/test_dodo_webhook.py` shows it answering once it is.
    assert client.post("/webhooks/dodo", content=b"{}").status_code == 404
    assert client.post("/webhooks/account-email", content=b"{}").status_code == 503
    assert client.post("/internal/v1/admin/institutions", json={}).status_code == 401
    assert client.get("/internal/v1/events?since=2026-01-01&until=2026-01-02").status_code == 401
    assert client.get("/internal/v1/exports/accounts").status_code == 401


def test_the_openapi_document_is_generated(client: TestClient) -> None:
    document = client.get("/openapi.json").json()

    assert document["info"]["title"] == "Eulen"
    assert document["info"]["version"] == API_VERSION


def test_no_endpoint_discloses_the_model_or_the_provider(client: TestClient) -> None:
    """§1, §26.3: one model, no selector, and no "powered by" line anywhere."""
    document = client.get("/openapi.json").text.lower()

    for term in ("deepseek", "openrouter", "supabase", "openai"):
        assert term not in document


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.TEST])
def test_the_development_profiles_serve_the_schema_and_its_page(environment: Environment) -> None:
    """The people building this backend read the schema at `/docs`."""
    client = TestClient(create_app(load_settings(environment)))

    assert client.get("/openapi.json").json()["info"]["title"] == "Eulen"
    assert "swagger-ui" in client.get("/docs").text

    logging.getLogger().handlers.clear()


def test_production_serves_neither_the_schema_nor_its_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§26.3: no endpoint discloses internal mechanics.

    FastAPI writes the document from the route docstrings, which name modules, files and
    design sections, so a deployment mounts neither path. Each is a `404` that keeps the strict
    CSP, because nothing is exempt where nothing is served. The document is still generated on
    demand, which is what the tests and CI's wheel check read.
    """
    for name in (*REQUIRED_IN_PRODUCTION, *PROCESSOR_SECRETS["stripe"]):
        monkeypatch.setenv(name.upper(), f"value-for-{name}")
    app = create_app(load_settings(Environment.PRODUCTION))
    # No lifespan: `create_app` mounts every route, and nothing here needs a dependency.
    client = TestClient(app)

    for path in (*sorted(DOCUMENTATION_PATHS), "/docs/oauth2-redirect"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert "default-src 'none'" in response.headers["Content-Security-Policy"], path
    assert app.openapi()["info"]["title"] == "Eulen"

    logging.getLogger().handlers.clear()


@pytest.mark.parametrize(
    ("failure", "status_code", "code"),
    [
        (ProviderServerError("vendor says 503"), 503, "provider_unavailable"),
        (ProviderTimeoutError("vendor timed out"), 503, "provider_unavailable"),
        (CredentialError("INFERENCE_API_KEY", "is malformed"), 503, "provider_unavailable"),
        (CostCeilingReachedError("internal words"), 429, "cost_ceiling_reached"),
        (FreeAllowanceSpentError("internal words"), 403, "free_allowance_exhausted"),
    ],
)
def test_a_model_call_that_fails_in_a_request_is_answered_with_its_own_code(
    failure: InferenceError, status_code: int, code: str
) -> None:
    app = create_app()

    @app.get("/fails")
    async def fails() -> None:
        raise failure

    answered = TestClient(app).get("/fails")

    assert answered.status_code == status_code, answered.text
    assert answered.json()["error"]["code"] == code
    assert str(failure) not in answered.text


def test_a_failure_nothing_handled_is_answered_and_logged_like_any_other() -> None:
    """A `500` CORS never touched is a network error to a browser, and the correlation id is all a
    student has to quote: the answer carries both, and the failure is logged under that id."""

    class Logged(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.ids: list[str | None] = []

        def emit(self, record: logging.LogRecord) -> None:
            assert record.exc_info is not None
            self.ids.append(current_correlation_id())

    origin = "https://app.eulen.ai"
    app = create_app(
        load_settings(Environment.LOCAL).model_copy(update={"cors_allowed_origins": (origin,)})
    )

    @app.get("/broken")
    async def broken() -> None:
        raise RuntimeError("deliberate")

    logged = Logged()
    middleware = logging.getLogger("eulen.observability.middleware")
    middleware.addHandler(logged)
    try:
        answered = TestClient(app, raise_server_exceptions=False).get(
            "/broken", headers={"Origin": origin}
        )
    finally:
        middleware.removeHandler(logged)
        logging.getLogger().handlers.clear()

    assert answered.status_code == 500
    assert "deliberate" not in answered.text
    assert answered.headers["access-control-allow-origin"] == origin
    assert answered.headers["X-Content-Type-Options"] == "nosniff"
    assert logged.ids == [answered.headers[CORRELATION_ID_HEADER]]


class Sent(BaseModel):
    words: str = Field(default="", max_length=5)
    level: float = Field(default=1.0, allow_inf_nan=False)


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ('{"words": "\\ud83d"}', "string_unicode"),
        ('{"level": NaN}', "finite_number"),
        ('{"words": "far too long"}', "string_too_long"),
    ],
    ids=["half-an-emoji", "nan", "ordinary"],
)
def test_a_refused_value_never_breaks_the_refusal(body: str, kind: str) -> None:
    """FastAPI's `422` quotes the value back, and a response cannot carry the first two."""
    app = create_app(load_settings(Environment.LOCAL))

    @app.post("/sent")
    async def sent(body: Sent) -> None:
        raise AssertionError(f"{body} was accepted")

    answered = TestClient(app).post(
        "/sent", content=body, headers={"Content-Type": "application/json"}
    )
    logging.getLogger().handlers.clear()

    assert answered.status_code == 422
    [problem] = answered.json()["detail"]
    assert problem["type"] == kind
    assert problem["loc"][0] == "body"
    assert "input" not in problem
