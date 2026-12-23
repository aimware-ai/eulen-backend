"""A deadline-prep increment's citations, without the database (§10.12, BLK-7).

The end-to-end runs — a real chunk read back, rows written beside the delivered message —
are in `test_task_jobs.py`. This pins the piece that needs no storage: an increment that cites a
passage it was never given.
"""

from __future__ import annotations

from eulen.agent import tasks
from eulen.knowledge.citations import Verdict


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
