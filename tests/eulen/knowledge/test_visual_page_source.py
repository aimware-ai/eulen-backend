"""`VisualPageSource`'s degradation contract (§33.1 item 5, §10.11, §32.44).

**The property under test is never worse than the book library was before this feature
existed.** An unconfigured embedder, a timeout, a provider error, or a query that matched
no visually-embedded page must all resolve to exactly what `library.book_library` already
returns — never to `error`, never to `absent`, and never silently to fewer passages than
the existing hybrid ranking would have found. Against real Postgres for the delegate's own
behaviour, matching `test_library.py`'s own discipline; the visual embedder is a fake
implementing `VisualEmbedder`, because what is under test here is this class's own
fallback logic, not the real HTTP transport `visual_embedding.py`'s own tests would cover.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest

from config.base import AppSettings
from eulen.accounts.buckets import BucketEngine
from eulen.accounts.credits import CreditService
from eulen.accounts.events.tinybird import CostLedgerStream
from eulen.data.engine import Database
from eulen.data.redis import RedisConnection
from eulen.inference.client import ProviderRejectedRequestError, ProviderServerError
from eulen.inference.visual_embedding import PageEmbeddingResult
from eulen.knowledge import corpus, library
from eulen.knowledge.models import CapabilityState, DocumentKind, PageEmbeddingRole
from eulen.knowledge.rerank import NoReranker
from eulen.knowledge.scope import Scope, ScopeKind
from eulen.knowledge.sources import SourceRequest

VISUAL_MODEL = "cohere/embed-5-fast"
VISUAL_DIMENSIONS = 2048


def _visual_unit_vector(axis: int) -> tuple[float, ...]:
    """A deterministic 2048-dimension embedding, 1.0 on one axis — exact cosine
    similarity (1.0 for the same axis, 0.0 for a different one) independent of any real
    model, matching `test_page_ranking.py`'s own convention."""
    vector = [0.0] * VISUAL_DIMENSIONS
    vector[axis] = 1.0
    return tuple(vector)


@dataclass
class FakeEmbedder:
    """A `VisualEmbedder`, controlled by the test rather than by a real provider."""

    configured: bool = True
    vector: tuple[float, ...] = _visual_unit_vector(0)
    raises: Exception | None = None
    delay_seconds: float = 0.0
    calls: int = 0
    retried: int = 0

    @property
    def is_configured(self) -> bool:
        return self.configured

    async def embed_document(self, *, image: bytes, text: str | None) -> PageEmbeddingResult:
        raise NotImplementedError("The rung under test only ever embeds queries.")

    async def embed_query(self, text: str) -> PageEmbeddingResult:
        self.calls += 1
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if self.raises is not None:
            raise self.raises
        return PageEmbeddingResult(
            vector=self.vector, input_tokens=len(text.split()), retried_attempts=self.retried
        )


def _rung(
    database: Database, metering: CreditService, embedder: FakeEmbedder, **overrides: Any
) -> library.VisualPageSource:
    defaults: dict[str, Any] = {
        "database": database,
        "metering": metering,
        "reranker": NoReranker(),
        "embedding_model": None,
        "english_configuration": "english",
        "arabic_configuration": "arabic",
        "candidate_limit": 50,
        "relevance_floor": 0.0,
        "embedder": embedder,
        "visual_model": VISUAL_MODEL,
        "visual_candidate_limit": 50,
        "visual_relevance_floor": 0.5,
        "visual_query_timeout_seconds": 1.0,
    }
    defaults.update(overrides)
    return library.book_library_visual(**defaults)


@pytest.fixture
def metering(
    database_settings: AppSettings, redis: RedisConnection, database: Database
) -> CreditService:
    """The real metering service: a visual query's embedding is charged like any call (§18.9)."""
    return CreditService(
        database_settings,
        BucketEngine(redis),
        CostLedgerStream(httpx2.AsyncClient(), api_url=None, token=None, datasource="unused"),
        database=database,
        overage_purchasable=False,
    )


def _request(**overrides: Any) -> SourceRequest:
    base: dict[str, Any] = {
        "query": "how does mitosis separate chromosomes",
        "language": "en",
        "embedding": None,
        "wanted": 8,
        "deadline_seconds": 5.0,
    }
    base.update(overrides)
    return SourceRequest(**base)


async def _cleared_document(database: Database) -> uuid.UUID:
    async with database.session() as session:
        document = await corpus.add_document(
            session,
            kind=DocumentKind.BOOK,
            title="A textbook",
            language="en",
            licence_cleared_at=datetime.now(UTC),
        )
        await session.commit()
        return document.id


async def _page_embedding(
    database: Database, document_id: uuid.UUID, *, page: int, vector: tuple[float, ...]
) -> None:
    from eulen.knowledge.models import CorpusDocument

    async with database.session() as session:
        document = await session.get(CorpusDocument, document_id)
        assert document is not None
        await corpus.add_page_embedding(
            session,
            document,
            page=page,
            model=VISUAL_MODEL,
            role=PageEmbeddingRole.VISUAL_TEXT,
            embedding=list(vector),
        )
        await session.commit()


async def _chunk(database: Database, document_id: uuid.UUID, *, page: int, text: str) -> None:
    from eulen.knowledge.models import CorpusDocument

    async with database.session() as session:
        document = await session.get(CorpusDocument, document_id)
        assert document is not None
        await corpus.add_chunk(
            session,
            document,
            body=text,
            order_index=page,
            page=page,
            bbox={"top": 0.0, "left": 0.0, "width": 1.0, "height": 1.0},
            english_configuration="english",
            arabic_configuration="arabic",
        )
        await session.commit()


# --------------------------------------------------- degrades to the existing ranking ---


async def test_an_unconfigured_embedder_delegates_without_attempting_a_call(
    database: Database,
    metering: CreditService,
) -> None:
    """§32.44's "configuration is not availability" honesty: no model configured means
    the rung behaves exactly as `book_library` alone always has, and never spends a call
    finding that out."""
    embedder = FakeEmbedder(configured=False)

    outcome = await _rung(database, metering, embedder).search(_request())

    assert embedder.calls == 0
    assert outcome.state is CapabilityState.ABSENT  # the delegate's own answer: empty corpus


async def test_a_visual_timeout_falls_back_to_the_existing_ranking(
    database: Database, metering: CreditService
) -> None:
    """A slow provider degrades this rung's ranking, never the rung's availability."""
    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    embedder = FakeEmbedder(delay_seconds=5.0)
    await _page_embedding(database, document_id, page=1, vector=_visual_unit_vector(0))

    outcome = await _rung(database, metering, embedder, visual_query_timeout_seconds=0.05).search(
        _request()
    )

    assert outcome.state is CapabilityState.OK
    assert any("Mitosis" in p.text for p in outcome.passages)
    assert embedder.calls == 1


async def test_a_visual_provider_error_falls_back_to_the_existing_ranking(
    database: Database,
    metering: CreditService,
) -> None:
    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    embedder = FakeEmbedder(raises=RuntimeError("provider unavailable"))
    await _page_embedding(database, document_id, page=1, vector=_visual_unit_vector(0))

    outcome = await _rung(database, metering, embedder).search(_request())

    assert outcome.state is CapabilityState.OK
    assert any("Mitosis" in p.text for p in outcome.passages)


@pytest.mark.parametrize(
    ("raised", "billed"),
    [
        (ProviderServerError("down"), True),
        (ProviderRejectedRequestError(400, "refused"), False),
    ],
)
async def test_a_failed_query_embedding_stays_on_the_record_only_if_it_may_have_been_billed(
    database: Database,
    metering: CreditService,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    billed: bool,
) -> None:
    """§32.110: a server error may be on the gateway's invoice; a refusal ran nothing."""
    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    await _page_embedding(database, document_id, page=1, vector=_visual_unit_vector(0))
    concluded: list[bool] = []

    async def conclude(*_: Any, billed: bool) -> None:
        concluded.append(billed)

    monkeypatch.setattr(library, "conclude_vendor", conclude)

    await _rung(database, metering, FakeEmbedder(raises=raised)).search(_request())

    assert concluded == [billed]


async def test_an_attempt_a_server_error_ended_is_charged_beside_the_answer(
    database: Database, metering: CreditService, monkeypatch: pytest.MonkeyPatch
) -> None:
    document_id = await _cleared_document(database)
    vector = _visual_unit_vector(0)
    await _page_embedding(database, document_id, page=1, vector=vector)
    await _chunk(database, document_id, page=1, text="The visually-ranked page.")
    charged: list[Any] = []

    async def charge(*_: Any, call: Any, **__: Any) -> None:
        charged.append(call)

    monkeypatch.setattr(library, "charge_call", charge)

    await _rung(database, metering, FakeEmbedder(vector=vector, retried=1)).search(_request())

    answered, retried = charged
    assert not answered.estimated
    assert retried.estimated
    assert retried.input_tokens == answered.input_tokens


async def test_a_visually_unmatched_query_falls_back_rather_than_reporting_empty(
    database: Database,
    metering: CreditService,
) -> None:
    """No page of the library has a vector yet, and the hybrid arm still has full coverage."""
    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    # No page embedding exists at all for this document.
    embedder = FakeEmbedder(vector=_visual_unit_vector(1))

    outcome = await _rung(database, metering, embedder).search(_request())

    assert outcome.state is CapabilityState.OK
    assert any("Mitosis" in p.text for p in outcome.passages)
    assert embedder.calls == 0


async def test_a_book_still_waiting_for_its_vectors_is_not_left_out(
    database: Database, metering: CreditService
) -> None:
    """The visual arm ranks only what has been embedded. While one book has not been, the hybrid
    ranking answers from the whole library, and no query embedding is paid for."""
    vector = _visual_unit_vector(0)
    embedded = await _cleared_document(database)
    await _chunk(database, embedded, page=1, text="Ohm's law relates voltage and current.")
    await _page_embedding(database, embedded, page=1, vector=vector)
    waiting = await _cleared_document(database)
    await _chunk(database, waiting, page=1, text="Mitosis separates chromosomes.")
    embedder = FakeEmbedder(vector=vector)

    outcome = await _rung(database, metering, embedder).search(_request())

    assert [passage.document_id for passage in outcome.passages] == [waiting]
    assert embedder.calls == 0


async def test_a_scope_excluded_query_delegates_without_attempting_a_visual_call(
    database: Database,
    metering: CreditService,
) -> None:
    """§10.6's explicit scope excludes the book library identically whether the answer
    would come from the visual arm or the hybrid one — checked before either runs."""
    embedder = FakeEmbedder()
    scope = Scope(kind=ScopeKind.ATTACHMENT, ids=(uuid.uuid4(),))

    outcome = await _rung(database, metering, embedder).search(_request(scope=scope))

    assert embedder.calls == 0
    assert outcome.state is CapabilityState.NOT_CHECKED


@pytest.mark.parametrize("excluded", ["uncleared", "other_model", "other_kind"])
async def test_ineligible_pages_do_not_trigger_paid_visual_queries(
    database: Database, metering: CreditService, excluded: str
) -> None:
    from eulen.knowledge.models import CorpusDocument, CorpusPageEmbedding

    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    await _page_embedding(database, document_id, page=1, vector=_visual_unit_vector(0))
    request = _request()
    async with database.session() as session:
        if excluded in ("uncleared", "other_kind"):
            document = await session.get(CorpusDocument, document_id)
            assert document is not None
            if excluded == "uncleared":
                document.licence_cleared_at = None
            else:
                document.kind = DocumentKind.USER_UPLOAD
        else:
            page = await session.get(CorpusPageEmbedding, (document_id, 1, VISUAL_MODEL))
            assert page is not None
            page.model = "another-model"
    embedder = FakeEmbedder()
    await _rung(database, metering, embedder).search(request)
    assert embedder.calls == 0


# ----------------------------------------------------------------- the visual arm hits ---


async def test_a_visual_hit_is_served_without_touching_the_delegate(
    database: Database, metering: CreditService
) -> None:
    """When the visual arm finds something, that is the answer — the delegate's own
    (unrelated) content must not appear alongside it."""
    document_id = await _cleared_document(database)
    vector = _visual_unit_vector(0)
    await _page_embedding(database, document_id, page=1, vector=vector)
    await _chunk(database, document_id, page=1, text="The visually-ranked page.")
    embedder = FakeEmbedder(vector=vector)

    outcome = await _rung(database, metering, embedder).search(_request())

    assert outcome.state is CapabilityState.OK
    assert [p.text for p in outcome.passages] == ["The visually-ranked page."]
    assert embedder.calls == 1


# ------------------------------------------- the Hold's fallback, charged to the student ---


async def test_the_holds_refusal_falls_back_and_its_rerank_is_charged_to_the_student_once(
    database: Database, metering: CreditService
) -> None:
    """The production path while visual ingestion is on Hold: the provider refuses the
    visual call (the live HTTP 405), the hybrid arm answers, and the billed rerank that
    ordered it lands on the asking student's action as exactly one reranking line, priced
    from the provider's receipt and never also recorded as Eulen's (§32.83,
    founder decision 2026-10-15)."""
    from decimal import Decimal

    from sqlalchemy import select

    from eulen.accounts.ledger import ComputePurpose, ModelCall
    from eulen.accounts.metering import Action, LedgerLine
    from eulen.accounts.models import User
    from eulen.accounts.subscriptions import Subscription, SubscriptionStatus, Tier
    from eulen.inference.client import CredentialReference, ProviderRejectedRequestError
    from eulen.knowledge.rerank import HostedReranker

    rerank_model = "cohere/rerank-5-fast"
    document_id = await _cleared_document(database)
    await _chunk(database, document_id, page=1, text="Mitosis separates chromosomes.")
    # A second matching chunk, so the hybrid arm has an order to rerank: one candidate has one
    # order, and the stage sends a single candidate to no route (`HostedReranker.rerank`).
    await _chunk(database, document_id, page=2, text="During mitosis the chromosomes separate.")
    await _page_embedding(database, document_id, page=1, vector=_visual_unit_vector(0))
    embedder = FakeEmbedder(
        raises=ProviderRejectedRequestError(
            405,
            "Model cohere/embed-5-fast does not accept image input",
        )
    )
    platform: list[ModelCall] = []

    async def record(call: ModelCall) -> None:
        platform.append(call)

    reranker = HostedReranker(
        base_url="https://openrouter.ai/api/v1",
        model=rerank_model,
        credential=CredentialReference(entry_point="MODEL_GATEWAY_API_KEY", read=lambda: "k" * 24),
        timeout_seconds=5.0,
        max_retries=0,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200,
                    json={
                        "results": [
                            {"index": index, "relevance_score": 0.9}
                            for index in range(len(json.loads(request.content)["documents"]))
                        ],
                        "usage": {"total_tokens": 217},
                    },
                )
            )
        ),
        record=record,
    )
    async with database.session() as session:
        student = User(email=f"{uuid.uuid4().hex}@example.edu.jo")
        session.add(student)
        await session.flush()
        subscription = Subscription(
            user_id=student.id, tier=Tier.MAX, status=SubscriptionStatus.ACTIVE
        )
    # A Deep Research run states its own hold, as the pilot's runs did. The admission holds
    # a transaction of its own, so the student it is for is committed first — the same order
    # every production caller has already gone through, since an account exists before
    # anything is metered against it.
    admission = await metering.reserve(
        subscription,
        action=Action.DEEP_RESEARCH,
        now=datetime.now(UTC),
        hold=Decimal(42),
    )
    assert admission.reservation is not None

    outcome = await _rung(database, metering, embedder, reranker=reranker).search(
        _request(reservation_id=admission.reservation.id)
    )

    assert outcome.state is CapabilityState.OK
    assert any("Mitosis" in p.text for p in outcome.passages)
    assert embedder.calls == 1
    assert platform == []
    async with database.session() as session:
        lines = (
            (
                await session.execute(
                    select(LedgerLine).where(LedgerLine.reservation_id == admission.reservation.id)
                )
            )
            .scalars()
            .all()
        )
    [line] = lines
    assert line.purpose == ComputePurpose.RERANKING.value
    assert line.model_requested == rerank_model
    assert line.input_tokens == 217
    assert line.user_id == student.id
    assert line.credits > 0
