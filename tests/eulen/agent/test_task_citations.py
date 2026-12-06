"""A deadline-prep increment's citations, without the database (§10.12, BLK-7).

The end-to-end runs — a real chunk read back, rows written beside the delivered message —
are in `test_task_jobs.py`. These pin the two pieces that need no storage: the card source's
block, and an increment that cites a passage it was never given.
"""

from __future__ import annotations

import uuid

from eulen.agent import tasks
from eulen.knowledge import passages
from eulen.knowledge.citations import Verdict
from eulen.knowledge.models import CapabilityState
from eulen.knowledge.passages import Passage


def _passage() -> Passage:
    return Passage(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="Statistics for Students",
        text="A hypothesis test compares an observed statistic with its null distribution.",
        disclosure="a book",
        score=1.0,
        page=12,
    )


def test_the_card_source_is_the_increments_block_without_the_citation_contract() -> None:
    body = passages.block([_passage()])
    assert body is not None and passages.CITATION_INSTRUCTION in body

    source = tasks._uncited(body)

    assert passages.CITATION_INSTRUCTION not in source
    assert source.startswith(f"{passages.GROUNDING_OPEN}\n\n{passages.DISCLOSURE_INSTRUCTION}")
    assert source.endswith(passages.GROUNDING_CLOSE)
    assert passages.render([_passage()]).split("\n", 1)[1] in source


def test_the_card_source_of_an_ungrounded_run_is_unchanged() -> None:
    nothing = passages.block([], [("course material", CapabilityState.EMPTY)]) or ""
    assert tasks._uncited(nothing) == nothing


async def test_an_increment_citing_a_passage_it_was_never_given_is_released_uncited() -> None:
    """No passages, so nothing is read; `[1]` names nothing and is removed, and the failure
    is kept with no chunk — counted, and given no row."""

    class Unread:
        def session(self) -> object:
            raise AssertionError("an increment with no passages read the corpus")

    text, checked = await tasks._verified(
        Unread(),  # type: ignore[arg-type]
        'It says "compares an observed statistic" [1].',
        (),
    )

    assert text == 'It says "compares an observed statistic".'
    [failure] = checked
    assert failure.verdict is Verdict.UNKNOWN_PASSAGE
    assert failure.chunk_id is None
