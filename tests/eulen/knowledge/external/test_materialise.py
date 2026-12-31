"""External results becoming the `corpus_chunks` rows a citation must reference (§29.3).

**A passage that is not a chunk cannot be cited**, and that is a schema fact rather than a
convention: `message_citations.chunk_id` is a foreign key onto `corpus_chunks`, and §10.12's
enforcer verifies a quotation against the chunk *read back from the corpus*. An external rung
returning passages with no chunk id would produce answers whose citations could not be stored
and whose quotations could not be verified.

The identity tests are the other half. Two students asking one question meet the same paper,
and a fresh UUID per fetch would give one paper two documents, two chunk sets and two
embeddings — turning §10.10's "shared cache, not fetch-per-user-per-query" into a statement
that holds for the extracted text and is false for everything downstream of it.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from eulen.accounts.models import User
from eulen.chat.models import Message, MessageCitation, MessageRole, Thread
from eulen.data.engine import QUEUED_SESSIONS, Database
from eulen.knowledge import corpus, ranking
from eulen.knowledge.external.boundary import chunk_text
from eulen.knowledge.external.materialise import (
    ExternalCandidate,
    materialise,
    materialise_alone,
    materialise_each,
)
from eulen.knowledge.external.models import document_identity
from eulen.knowledge.models import (
    CorpusChunk,
    CorpusDocument,
    CorpusLexemeFrequency,
    CorpusLexemeTotal,
    DocumentKind,
)
from eulen.knowledge.passages import Passage
from eulen.knowledge.sources import PREPRINT_NOTE, SourceKind
from tests.conftest import LOCK_WAIT_TIMEOUT_SECONDS, until_waiting_on_a_lock

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)

ABSTRACT = (
    "This replication found no association between the intervention and recovery rates "
    "across a pre-registered cohort of 1,200 participants recruited in three hospitals."
)

ARABIC_ABSTRACT = (
    "هدفت هذه الدراسة إلى قياس أثر التعليم الإلكتروني على التحصيل الدراسي لدى طلبة "
    "الجامعات الأردنية خلال العام الدراسي الماضي."
)


def candidate(
    canonical_id: str = "doi:10.1/x",
    *,
    text: str = ABSTRACT,
    title: str = "A replication",
    language: str = "en",
    kind: DocumentKind = DocumentKind.PAPER,
    registrant_preprint: bool | None = None,
) -> ExternalCandidate:
    return ExternalCandidate(
        canonical_id=canonical_id,
        title=title,
        text=text,
        language=language,
        kind=kind,
        url="https://doi.org/10.1/x",
        registrant_preprint=registrant_preprint,
    )


async def write(session: AsyncSession, item: ExternalCandidate) -> tuple[Passage, ...]:
    return await materialise(
        session,
        item,
        disclosure=SourceKind.ACADEMIC.disclosure,
        english_configuration="english",
        arabic_configuration="arabic",
        now=NOW,
    )


async def write_alone(database: Database, item: ExternalCandidate) -> tuple[Passage, ...]:
    """As a rung writes it: in a transaction of its own."""
    return await materialise_alone(
        database,
        item,
        disclosure=SourceKind.ACADEMIC.disclosure,
        english_configuration="english",
        arabic_configuration="arabic",
        now=NOW,
    )


async def assert_statistics_are_exact(database: Database) -> None:
    """Every stored count is what counting the shared corpus's current chunks again gives."""
    async with database.session() as session:
        counted = await session.execute(
            text(
                "SELECT c.search_config, t.word, count(*) FROM corpus_chunks AS c "
                "JOIN unnest(c.search_vector) AS t(word, positions, weights) ON TRUE "
                "WHERE c.superseded_at IS NULL GROUP BY 1, 2"
            )
        )
        totals = await session.execute(
            text(
                "SELECT search_config, count(*) FROM corpus_chunks "
                "WHERE superseded_at IS NULL GROUP BY 1"
            )
        )
        expected = {(config, word): count for config, word, count in counted}
        expected_totals = dict(totals.tuples().all())
        frequencies = await session.execute(
            select(
                CorpusLexemeFrequency.config_name,
                CorpusLexemeFrequency.lexeme,
                CorpusLexemeFrequency.chunk_count,
            )
        )
        assert {(config, word): count for config, word, count in frequencies} == expected
        stored = await session.execute(
            select(CorpusLexemeTotal.config_name, CorpusLexemeTotal.chunk_count)
        )
        assert dict(stored.tuples().all()) == expected_totals


# ------------------------------------------------------------------ citable at all ---


async def test_a_materialised_passage_points_at_a_real_chunk(session: AsyncSession) -> None:
    """The whole reason this module exists.

    §10.12 reads the chunk back from the corpus to verify a quotation, which is what proves
    the *claim* is true of the document rather than merely proving the model copied what it
    was handed.
    """
    passages = await write(session, candidate())

    assert passages
    stored = await session.get(CorpusChunk, passages[0].chunk_id)
    assert stored is not None
    assert stored.text == passages[0].text


async def test_the_stored_text_is_the_span_actually_retrieved(session: AsyncSession) -> None:
    """Nothing is rewritten on the way in.

    §10.8 is explicit that full paper text is unavailable in the general case, so what is
    stored is the abstract span retrieved — and text tidied on the way in is text no quotation
    can be proved against, which would show up as a verification failure paid for out of
    Eulen's own pocket (§18.9 Group B).
    """
    passages = await write(session, candidate())

    assert "1,200 participants" in " ".join(p.text for p in passages)


async def test_a_web_passage_carries_no_page_or_bbox(session: AsyncSession) -> None:
    """A paper abstract and a web page have no page 3.

    Inventing one would produce a citation that renders a highlight nobody can open, and
    `corpus_chunks`' check constraint pairs the two columns so a bbox without a page cannot
    exist at all.
    """
    passages = await write(session, candidate(kind=DocumentKind.WEB))

    assert all(p.page is None and p.bbox is None for p in passages)


async def test_the_disclosure_travels_on_the_passage(session: AsyncSession) -> None:
    """§22.4's rule as text: the model is told what each passage actually is before it writes
    a sentence about it, so misrepresenting it would require contradicting the line above."""
    passages = await write(session, candidate())

    assert all(p.disclosure == SourceKind.ACADEMIC.disclosure for p in passages)


async def test_a_candidates_own_disclosure_overrides_the_batch_default(
    session: AsyncSession,
) -> None:
    """§33.1 item 6: one rung's own candidates are no longer always one kind of evidence.

    Every candidate before this item left `disclosure` unset and took the batch default —
    asserted below by `own` staying silent about the field entirely. `override` is what a
    rung whose own results mix an abstract and a passage from inside the same paper now
    needs, and it is a property of the *candidate*, not a second argument to this call.
    """
    own = candidate(canonical_id="doi:10.1/own")
    override = ExternalCandidate(
        canonical_id="firecrawl:p1#deadbeef",
        title="An excerpt",
        text="a body passage, not an abstract",
        language="en",
        kind=DocumentKind.PAPER,
        url="",
        disclosure="a passage from an academic paper",
    )

    default_passages = await write(session, own)
    override_passages = await materialise(
        session,
        override,
        disclosure=SourceKind.ACADEMIC.disclosure,
        english_configuration="english",
        arabic_configuration="arabic",
        now=NOW,
    )

    assert all(p.disclosure == SourceKind.ACADEMIC.disclosure for p in default_passages)
    assert all(p.disclosure == "a passage from an academic paper" for p in override_passages)


async def test_a_preprint_is_recorded_as_one_and_described_as_one(session: AsyncSession) -> None:
    """The decision is made once, where the document is written, and stored on it - so it holds
    wherever the document is read, not only while a rung is fetching it."""
    deposit = "doi:10.48550/arxiv.2403.00001"
    passages = await write(session, candidate(deposit))

    document = await session.get(CorpusDocument, document_identity(deposit))
    assert document is not None
    assert document.preprint
    assert all(p.disclosure == PREPRINT_NOTE for p in passages)


async def test_a_journal_article_is_not_recorded_as_a_preprint(session: AsyncSession) -> None:
    passages = await write(session, candidate("doi:10.1016/j.cell.2024.01.001"))

    document = await session.get(
        CorpusDocument, document_identity("doi:10.1016/j.cell.2024.01.001")
    )
    assert document is not None
    assert not document.preprint
    assert all(p.disclosure == SourceKind.ACADEMIC.disclosure for p in passages)


async def test_a_preprint_keeps_a_candidates_own_more_specific_description(
    session: AsyncSession,
) -> None:
    """Rung 4's "the abstract of an academic paper" says an abstract is not a body passage
    (§10.8); being a preprint adds to that, it does not replace it."""
    abstract = ExternalCandidate(
        canonical_id="doi:10.48550/arxiv.2403.00001",
        title="A preprint",
        text=ABSTRACT,
        language="en",
        kind=DocumentKind.PAPER,
        disclosure="the abstract of an academic paper",
    )

    passages = await write(session, abstract)

    assert all(
        p.disclosure == f"the abstract of an academic paper ({PREPRINT_NOTE})" for p in passages
    )


async def test_meeting_a_stored_paper_again_brings_its_description_up_to_date(
    session: AsyncSession,
) -> None:
    """A document written before the column existed, or before the list named its server, is
    false until the source is met again - which is what makes the migration's backfill a
    convenience rather than a requirement."""
    await write(session, candidate("doi:10.2139/ssrn.1234567"))
    document = await session.get(CorpusDocument, document_identity("doi:10.2139/ssrn.1234567"))
    assert document is not None
    document.preprint = False
    await session.flush()

    passages = await write(session, candidate("doi:10.2139/ssrn.1234567"))

    assert document.preprint
    assert all(p.disclosure == PREPRINT_NOTE for p in passages)


async def test_a_registrant_that_says_preprint_labels_what_the_venue_cannot(
    session: AsyncSession,
) -> None:
    """The record rung, where it is the only one that can speak.

    `10.5281` is Zenodo, a general repository holding datasets, software and registrations
    beside its preprints, so the identifier says nothing and only DataCite's `Preprint` does.
    This is the whole of the gap the record rung closes, asserted at the write rather than at
    the rule, because the rule's own cases are offline (`test_preprints.py`).
    """
    canonical_id = "doi:10.5281/zenodo.23451666"

    passages = await write(session, candidate(canonical_id, registrant_preprint=True))

    document = await session.get(CorpusDocument, document_identity(canonical_id))
    assert document is not None
    assert document.preprint
    assert all(p.disclosure == PREPRINT_NOTE for p in passages)


async def test_a_registrant_that_does_not_answer_leaves_the_label_it_gave_before(
    session: AsyncSession,
) -> None:
    """A registrant that is slow or paced out on a later turn has not said anything new, and one
    that answers has."""
    canonical_id = "doi:10.5281/zenodo.23451666"
    await write(session, candidate(canonical_id, registrant_preprint=True))

    silent = await write(session, candidate(canonical_id, registrant_preprint=None))
    denied = await write(session, candidate(canonical_id, registrant_preprint=False))

    assert {p.disclosure for p in silent} == {PREPRINT_NOTE}
    assert {p.disclosure for p in denied} == {SourceKind.ACADEMIC.disclosure}


async def test_a_mixed_prefix_without_a_registrant_assertion_is_left_unlabelled(
    session: AsyncSession,
) -> None:
    """A paper met for the first time keeps the generic disclosure on either non-assertion.

    `False` means a registrant was consulted and said this is something else — a Zenodo dataset
    beside the preprint above, which must not be described as unreviewed literature. `None`
    means none was consulted at all, which is not an answer and is never read as a denial.
    """
    for canonical_id, declared in (
        ("doi:10.5281/zenodo.123456", False),
        ("doi:10.5281/zenodo.654321", None),
    ):
        passages = await write(session, candidate(canonical_id, registrant_preprint=declared))

        document = await session.get(CorpusDocument, document_identity(canonical_id))
        assert document is not None
        assert not document.preprint
        assert all(p.disclosure == SourceKind.ACADEMIC.disclosure for p in passages)


async def test_the_venue_rung_wins_over_a_registrant_that_denies_it(
    session: AsyncSession,
) -> None:
    """**The precedence regression.** SSRN files 16.08% of its deposits `journal-article`, in
    its own "SSRN Electronic Journal" container, and arXiv registers at DataCite as
    `Text`/`Article`. A materialiser that read `registrant_preprint` as *the* answer rather than
    as a second rung consulted only where the venue is silent would strip the preprint label
    from the two largest preprint servers in the corpus.
    """
    canonical_id = "doi:10.2139/ssrn.4711723"

    passages = await write(session, candidate(canonical_id, registrant_preprint=False))

    document = await session.get(CorpusDocument, document_identity(canonical_id))
    assert document is not None
    assert document.preprint
    assert all(p.disclosure == PREPRINT_NOTE for p in passages)


# --------------------------------------------------------------------- identity ---


def test_identity_is_derived_and_stable() -> None:
    """Deterministic across processes, deployments and restarts.

    A namespace regenerated at boot would mint a second copy of every paper on every deploy,
    which is the duplication this function exists to prevent.
    """
    assert document_identity("doi:10.1/x") == document_identity("doi:10.1/X")
    assert document_identity("doi:10.1/x") != document_identity("openalex:10.1/x")


async def test_re_encountering_a_source_updates_rather_than_duplicates(
    session: AsyncSession,
) -> None:
    """Two students asking one question meet one paper.

    Without this, §10.10's "shared cache, not fetch-per-user-per-query" would hold for the
    extracted text and be false for the documents, chunks and embeddings downstream of it.
    """
    first = await write(session, candidate())
    second = await write(session, candidate())

    documents = await session.scalar(select(func.count()).select_from(CorpusDocument))
    assert documents == 1
    assert {p.chunk_id for p in first} == {p.chunk_id for p in second}


LONG_BODY = " ".join(f"w{index:04d}" for index in range(1, 1200))
"""One paragraph far past the 1,400-character window, so `boundary.chunk_text` advances by its
1,250-character stride and the retrieval windows it cuts **overlap**.

That overlap is deliberate — a claim straddling a boundary has to be quotable from one side
(§10.12) — and it is exactly why the old identity check could not work: reassembling the body
out of the stored chunks concatenated the overlap twice and matched the body on no re-encounter
at all."""


def test_a_body_cannot_be_reassembled_out_of_the_chunks_cut_from_it() -> None:
    """Why the identity check is a hash rather than a join.

    `boundary.chunk_text` cuts **overlapping** retrieval windows — deliberately, so a claim
    straddling a boundary is quotable from one side (§10.12) — so concatenating them back
    duplicates every overlap and equals the body on no document long enough to overlap. A
    check built on that join reports "changed" on every meeting of an unchanged source,
    which is what this module used to do.
    """
    pieces = chunk_text(LONG_BODY)

    assert len(pieces) > 1
    assert sum(len(piece) for piece in pieces) > len(LONG_BODY)
    assert "\n\n".join(pieces) != LONG_BODY


async def test_re_encountering_an_unchanged_body_changes_nothing(session: AsyncSession) -> None:
    """§10.10's `Same` applied to the corpus: an unchanged source is a no-op.

    The old check rebuilt the body as `"\\n\\n".join(chunk.text …)` and compared strings. The
    chunks are overlapping retrieval windows, so the rebuild duplicated every overlap and never
    equalled the body — and every meeting of an unchanged source therefore superseded: the
    embeddings deleted, the chunk ids churned, and a citation a released answer already carried
    left pointing at retired rows while fresh ones were written beside them.
    """
    first = await write(session, candidate(text=LONG_BODY))
    second = await write(session, candidate(text=LONG_BODY))

    assert first
    assert {passage.chunk_id for passage in first} == {passage.chunk_id for passage in second}
    rows = list(
        (
            await session.execute(
                select(CorpusChunk).where(
                    CorpusChunk.document_id == document_identity("doi:10.1/x")
                )
            )
        ).scalars()
    )
    assert rows and all(row.superseded_at is None for row in rows)


async def test_a_changed_body_of_the_same_shape_still_retires_the_old_chunks(
    session: AsyncSession,
) -> None:
    """The other half: making the check cheap must not make it blind."""
    await write(session, candidate(text=LONG_BODY))
    revised = LONG_BODY.replace("w0001 w0002", "w0001 w0002 revised")

    await write(session, candidate(text=revised))

    rows = list(
        (
            await session.execute(
                select(CorpusChunk).where(
                    CorpusChunk.document_id == document_identity("doi:10.1/x")
                )
            )
        ).scalars()
    )
    current = [row for row in rows if row.superseded_at is None]
    retired = [row for row in rows if row.superseded_at is not None]
    assert retired and current
    assert any("revised" in row.text for row in current)
    assert all("revised" not in row.text for row in retired)


async def test_a_body_met_before_its_digest_was_recorded_is_still_recognised_as_unchanged(
    session: AsyncSession,
) -> None:
    """The derivation fallback, and that it costs only once.

    A row written before anything recorded a digest has no hash to compare, and its body is not
    recoverable from its chunks — so the check derives `chunk_text(body)` and compares units,
    which is the only faithful answer available. It then records the digest, so the next meeting
    compares two hashes rather than re-chunking the body again.
    """
    first = await write(session, candidate(text=LONG_BODY))
    document = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert document is not None and document.content_sha256 is not None
    document.content_sha256 = None
    await session.flush()

    second = await write(session, candidate(text=LONG_BODY))

    assert {passage.chunk_id for passage in first} == {passage.chunk_id for passage in second}
    reread = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert reread is not None and reread.content_sha256 is not None
    rows = list(
        (
            await session.execute(
                select(CorpusChunk).where(
                    CorpusChunk.document_id == document_identity("doi:10.1/x")
                )
            )
        ).scalars()
    )
    assert rows and all(row.superseded_at is None for row in rows)


async def test_a_body_revised_before_its_digest_was_recorded_still_retires_the_old_chunks(
    session: AsyncSession,
) -> None:
    """The other half of the derivation fallback: a revision is not the same body.

    With no digest to compare, the check derives `chunk_text(body)` and compares units. Two
    bodies that cut into the same number of units of the same shape are still two bodies, and
    calling them one would leave the retired text retrievable beside its replacement — the
    failure `test_changed_source_text_retires_the_old_chunks_rather_than_appending` exists to
    prevent, reached here through the fallback rather than through a hash.
    """
    await write(session, candidate(text=LONG_BODY))
    document = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert document is not None and document.content_sha256 is not None
    document.content_sha256 = None
    await session.flush()
    revised = LONG_BODY.replace("w0001 w0002", "w0001 w0002 revised")

    await write(session, candidate(text=revised))

    rows = list(
        (
            await session.execute(
                select(CorpusChunk).where(
                    CorpusChunk.document_id == document_identity("doi:10.1/x")
                )
            )
        ).scalars()
    )
    current = [row for row in rows if row.superseded_at is None]
    retired = [row for row in rows if row.superseded_at is not None]
    assert retired and current
    assert any("revised" in row.text for row in current)
    assert all("revised" not in row.text for row in retired)


async def test_changed_source_text_retires_the_old_chunks_rather_than_appending(
    session: AsyncSession,
) -> None:
    """**Appending would leave the superseded text retrievable.**

    A later answer grounded on a paragraph the document no longer contains is exactly the
    failure §10.12 exists to prevent — verified, and false.

    The old chunk is *retired*, not deleted (`knowledge/lifecycle.py`): it carries a
    `superseded_at` and `ranking.eligible()` no longer returns it, so nothing can ground on
    it again, while a citation a released answer already wrote still resolves to it. This
    assertion used to read "the old text is not in the table at all", which was the same
    guarantee enforced by destroying the row — and destroying it is what raised a
    foreign-key violation the moment anything had cited it (§3.6).
    """
    await write(session, candidate())
    revised = ABSTRACT.replace("1,200 participants", "1,450 participants")

    await write(session, candidate(text=revised))

    rows = list(
        (
            await session.execute(
                select(CorpusChunk).where(
                    CorpusChunk.document_id == document_identity("doi:10.1/x")
                )
            )
        ).scalars()
    )
    current = " ".join(row.text for row in rows if row.superseded_at is None)
    retired = " ".join(row.text for row in rows if row.superseded_at is not None)
    assert "1,450 participants" in current
    assert "1,200 participants" not in current
    assert "1,200 participants" in retired

    found = await ranking.lexical_arm(
        session,
        query="participants recruited hospitals pre-registered cohort",
        configuration="english",
        kinds=(DocumentKind.PAPER,),
        user_id=None,
        document_ids=None,
        limit=50,
    )
    retrievable = {candidate_row.chunk_id for candidate_row in found}
    assert retrievable and all(row.superseded_at is None for row in rows if row.id in retrievable)


@pytest.mark.parametrize("first", [0, 1])
async def test_a_paper_two_indexes_print_differently_settles_on_the_fuller_text(
    session: AsyncSession, first: int
) -> None:
    """Which index finds a paper changes from turn to turn, and each prints its own abstract."""
    printings = (ABSTRACT, f"Background: {ABSTRACT}")

    met = [
        await write(session, candidate(text=printings[(first + meeting) % 2]))
        for meeting in range(8)
    ]

    assert [passage.text for passage in met[-1]] == [printings[1]]
    written = await session.scalar(
        select(func.count())
        .select_from(CorpusChunk)
        .where(CorpusChunk.document_id == document_identity("doi:10.1/x"))
    )
    assert written == 2 + first


async def test_a_page_that_goes_back_to_an_earlier_text_is_stored_as_it_reads_now(
    session: AsyncSession,
) -> None:
    read = [
        await write(session, candidate(text=text, kind=DocumentKind.WEB))
        for text in (ABSTRACT, f"Corrected: {ABSTRACT}", ABSTRACT)
    ]

    assert [passage.text for passage in read[-1]] == [ABSTRACT]


async def test_a_changed_source_no_longer_fails_when_a_released_answer_cites_it(
    database: Database,
) -> None:
    """§3.6's defect, as the regression test it never had.

    This is the sharpest of the paths that deleted chunks, because it is the **request
    path**: a student meets an external source, its body has changed since somebody cited
    it, and the delete violates `fk_message_citations_chunk_id_corpus_chunks`.
    `materialise_alone` catches that as "an external result could not be materialised" and
    the rung continues without it — so the student silently loses the source, and loses it
    again on every later turn, because the body still differs.

    The assertion is deliberately end-to-end rather than on the lifecycle call: what
    regressed was not `supersede`, it was whether this path reaches it at all.
    """
    first = await write_alone(database, candidate())
    assert first
    async with database.session() as session:
        await _cite(session, first[0].chunk_id)

    revised = ABSTRACT.replace("1,200 participants", "1,450 participants")
    passages = await write_alone(database, candidate(text=revised))

    # Before the fix this was `()` — the violation was swallowed and the source vanished.
    assert passages
    assert "1,450 participants" in " ".join(passage.text for passage in passages)
    # And the citation that caused the violation still resolves to what it quoted.
    async with database.session() as session:
        resolved = await corpus.chunk_texts(session, [first[0].chunk_id])
    assert "1,200 participants" in resolved[first[0].chunk_id][0]


async def _cite(session: AsyncSession, chunk_id: uuid.UUID) -> None:
    """A released answer citing `chunk_id` — the row that made the delete a violation."""
    user = User(email=f"cites-{uuid.uuid4().hex[:8]}@example.test")
    session.add(user)
    await session.flush()
    thread = Thread(user_id=user.id, title="A thread")
    session.add(thread)
    await session.flush()
    identifier = uuid.uuid4()
    session.add(
        Message(
            id=identifier,
            thread_id=thread.id,
            role=MessageRole.ASSISTANT,
            content="The cohort was 1,200 participants.",
            branch_root_id=identifier,
            sequence=0,
        )
    )
    await session.flush()
    session.add(
        MessageCitation(
            message_id=identifier,
            chunk_id=chunk_id,
            quote="1,200 participants",
            char_start=0,
            char_end=18,
            verified=True,
        )
    )
    await session.flush()


async def test_a_retitled_document_takes_the_newer_title(session: AsyncSession) -> None:
    """A title is what a citation names, so a provider with better metadata should improve
    it rather than being ignored."""
    await write(session, candidate())
    await write(session, candidate(title="A pre-registered replication"))

    document = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert document is not None
    assert document.title == "A pre-registered replication"


# ------------------------------------------------------------------- retrievability ---


async def test_an_externally_sourced_document_is_licence_cleared_at_write_time(
    session: AsyncSession,
) -> None:
    """**Not a weakening of §29.2's gate** (§10.3.1, §32.61).

    §10.3.1's principle governs *textbooks*: clearance is recorded by an external legal
    process this backend cannot see, so the column stays null until that process reports in,
    and `ranking.eligible` filters on it unconditionally for every kind. For an open-access
    abstract the clearance question is answered at the moment of retrieval — and §32.61's own
    boundary paragraph says it "has no bearing on §10.3.1's textbook-clearance gate, which is
    a separate corpus under a separate, unchanged principle."

    The consequence is asserted rather than described: a document written here is
    *retrievable*, which is the whole point of writing it.
    """
    await write(session, candidate())

    document = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert document is not None
    assert document.licence_cleared_at is not None


async def test_a_materialised_paper_is_findable_by_the_lexical_arm(
    session: AsyncSession,
) -> None:
    """`corpus.add_chunk` is what computes `search_vector` under the document's language.

    A chunk inserted any other way is a chunk the lexical arm cannot rank — and it fails
    silently, because a null `tsvector` matches nothing rather than raising.
    """
    await write(session, candidate())

    found = await ranking.lexical_arm(
        session,
        query="recovery rates intervention",
        configuration="english",
        kinds=(DocumentKind.PAPER,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert found


async def test_an_arabic_abstract_is_lexed_under_the_arabic_configuration(
    session: AsyncSession,
) -> None:
    """§22.1 makes the two languages equal, and a BM25 arm running English stemming over
    Arabic text is an arm that does not rank."""
    await write(
        session,
        candidate("doi:10.1/ar", text=ARABIC_ABSTRACT, title="أثر التعليم", language="ar"),
    )

    found = await ranking.lexical_arm(
        session,
        query="التعليم الإلكتروني التحصيل",
        configuration="arabic",
        kinds=(DocumentKind.PAPER,),
        user_id=None,
        document_ids=None,
        limit=10,
    )

    assert found


async def test_an_externally_sourced_document_has_no_owner(session: AsyncSession) -> None:
    """§32.21's tenant filter: a document with no owner belongs to the corpus and is readable
    by everyone, which is right for a public paper and wrong for an upload."""
    await write(session, candidate())

    document = await session.get(CorpusDocument, document_identity("doi:10.1/x"))
    assert document is not None
    assert document.owner_user_id is None


# ------------------------------------------------------------------- degradation ---


async def test_a_candidate_with_no_text_yields_nothing(session: AsyncSession) -> None:
    """`empty` from the rung's side, not an error: a record whose abstract is missing is a
    real record with nothing to ground on."""
    assert await write(session, candidate(text="   ")) == ()


async def test_a_candidate_the_database_refuses_costs_only_itself(database: Database) -> None:
    """§10.1.1's tolerance for a missing source, one level down: four usable results out of
    five is four usable results. A document without a language is a row Postgres refuses."""
    refused = replace(candidate("doi:10.1/b"), language=None)  # type: ignore[arg-type]

    written = await materialise_each(
        database,
        [candidate("doi:10.1/a"), refused, candidate("doi:10.1/c")],
        until=None,
        disclosure="",
        english_configuration="english",
        arabic_configuration="arabic",
        now=NOW,
    )

    assert [p.document_id for p in written] == [
        document_identity("doi:10.1/a"),
        document_identity("doi:10.1/c"),
    ]
    async with database.session() as session:
        assert await session.get(CorpusDocument, document_identity("doi:10.1/b")) is None


async def test_a_new_document_waits_for_the_statistics_only_once_it_is_written(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is one for the whole corpus. Taken before the document it was held over about
    seventeen statements, 0.15 to 0.4 s a paper, and ten turns at once spent their time in it."""
    lexed: list[int | None] = []
    real = corpus.lock_lexeme_statistics

    async def counting(session: AsyncSession) -> None:
        lexed.append(
            await session.scalar(
                select(func.count())
                .select_from(CorpusChunk)
                .where(CorpusChunk.search_vector.is_not(None))
            )
        )
        await real(session)

    monkeypatch.setattr(corpus, "lock_lexeme_statistics", counting)

    passages = await write_alone(database, candidate(text=f"{ABSTRACT} " * 40))

    assert len(passages) > 1
    assert lexed == [len(passages)]


async def test_two_turns_meeting_one_new_document_take_turns_rather_than_deadlocking(
    database: Database,
) -> None:
    """**The cycle a lock taken late could close.** The first turn has inserted the paper and waits
    for the statistics lock while it holds the paper's key; the second waits for that key. The
    holder of the lock wants neither, so the first goes on, and the second reuses what it wrote."""
    shared = candidate("doi:10.1/shared")

    async with database.session() as holder:
        await corpus.lock_lexeme_statistics(holder)
        turns = [asyncio.create_task(write_alone(database, shared)) for _ in range(2)]
        await until_waiting_on_a_lock(database, sessions=2)
    first, second = await asyncio.gather(*turns)

    assert first
    assert [p.chunk_id for p in first] == [p.chunk_id for p in second]
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(CorpusDocument)) == 1
    await assert_statistics_are_exact(database)


async def test_many_turns_writing_at_once_lose_nothing_and_count_exactly(
    database: Database,
) -> None:
    """The outside sources of one turn are asked together (§32.161), so several turns are twice as
    many writers. Each writes documents of its own, three that every other one also met, in an
    order of its own, and one that every turn met with a different text."""

    async def turn(number: int) -> list[int]:
        items = [
            *(candidate(f"doi:10.{number}/{index}") for index in range(4)),
            *(candidate(f"doi:10.1/shared-{index}") for index in range(3)),
            candidate("url:https://a.test/", kind=DocumentKind.WEB, text=f"{ABSTRACT} {number}"),
        ]
        random.Random(number).shuffle(items)
        return [len(await write_alone(database, item)) for item in items]

    written = await asyncio.gather(*(turn(number) for number in range(100, 108)))

    assert written == [[1] * 8] * 8
    await assert_statistics_are_exact(database)


async def test_new_documents_waiting_for_the_statistics_leave_connections_for_the_rest(
    database: Database,
) -> None:
    """Each waits while it holds a connection, so only `QUEUED_SESSIONS` of them may at once."""
    async with database.session() as writer:
        await corpus.lock_lexeme_statistics(writer)
        waiting = [
            asyncio.create_task(write_alone(database, candidate(f"doi:10.1/new-{index}")))
            for index in range(QUEUED_SESSIONS + 2)
        ]
        await until_waiting_on_a_lock(database, sessions=QUEUED_SESSIONS)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await until_waiting_on_a_lock(database, sessions=QUEUED_SESSIONS + 1)
    await asyncio.gather(*waiting)


async def test_a_changed_document_waits_for_the_statistics_before_it_touches_its_rows(
    database: Database,
) -> None:
    """Another writer can want the rows of a stored document, and one that waited for the lock with
    those rows held would close a cycle with it (`corpus.lock_lexeme_statistics`). The label is
    written before the text is, which takes the lock itself."""
    await write_alone(database, candidate())
    revised = replace(
        candidate(text=ABSTRACT.replace("1,200 participants", "1,450 participants")),
        registrant_preprint=True,
    )

    async with database.session() as other:
        await corpus.lock_lexeme_statistics(other)
        changing = asyncio.create_task(write_alone(database, revised))
        await until_waiting_on_a_lock(database)
        # Refused at once if the waiting turn held any of them.
        await other.execute(select(CorpusDocument.id).with_for_update(nowait=True))
        await other.execute(select(CorpusChunk.id).with_for_update(nowait=True))
    changed = await changing

    assert "1,450 participants" in changed[0].text
    await assert_statistics_are_exact(database)


async def test_a_turn_that_only_reuses_stored_results_does_not_wait_for_a_writer(
    database: Database,
) -> None:
    """A turn whose results are all stored and unchanged writes nothing, so it must not queue
    behind a writer: another turn's new pages, or a book being ingested. Nor behind the turns that
    do wait for it, who may hold every place `Database.queued` has."""
    stored = candidate("doi:10.1/stored")
    await write_alone(database, stored)

    async with database.session() as writer:
        await corpus.lock_lexeme_statistics(writer)
        waiting = [
            asyncio.create_task(write_alone(database, candidate(f"doi:10.1/new-{index}")))
            for index in range(QUEUED_SESSIONS + 1)
        ]
        await until_waiting_on_a_lock(database, sessions=QUEUED_SESSIONS)
        passages = await asyncio.wait_for(
            write_alone(database, stored), timeout=LOCK_WAIT_TIMEOUT_SECONDS
        )
    await asyncio.gather(*waiting)

    assert {p.document_id for p in passages} == {document_identity("doi:10.1/stored")}


@pytest.mark.parametrize("kind", [DocumentKind.PAPER, DocumentKind.WEB])
async def test_both_external_kinds_round_trip(session: AsyncSession, kind: DocumentKind) -> None:
    """§4.2 gives external content two kinds — a saved paper and a cached page — and both must
    be citable."""
    passages = await write(session, candidate(f"doi:10.1/{kind.value}", kind=kind))

    document = await session.get(CorpusDocument, document_identity(f"doi:10.1/{kind.value}"))
    assert document is not None
    assert document.kind is kind
    assert passages


def test_a_candidate_carries_the_provider_ordering() -> None:
    """`Passage.score` starts from the provider's own ranking, so a rung can rank before the
    reranker sees the candidates."""
    item = ExternalCandidate(
        canonical_id="doi:10.1/x",
        title="t",
        text=ABSTRACT,
        language="en",
        kind=DocumentKind.PAPER,
        score=0.75,
    )

    assert item.score == 0.75
    assert item.external_ids == {}
    assert isinstance(uuid.UUID(str(document_identity(item.canonical_id))), uuid.UUID)
