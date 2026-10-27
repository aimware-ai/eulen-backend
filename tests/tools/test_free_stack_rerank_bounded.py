"""The bounded reranker measurement's harness, over the committed campaign.

**The cross-encoder is replaced, and this is not a measurement of it.** Loading
`bge-reranker-v2-m3` is a 2 GB download and about 2.4 s per candidate on CPU, which is exactly
why the committed run was bounded. What these tests hold is everything around the model: which
pool it is shown, how its order is mapped back onto works (including duplicate texts), which
metrics are computed on what, and that every runtime figure in the report is measured by the
run that writes it. The stand-in ranks by the committed grades — an oracle — so the expected
effect on nDCG is known exactly: it can only rise, and precision at a full-depth reorder
cannot move.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from rerankers.documents import Document
from rerankers.results import RankedResults, Result

from tools import free_stack_rerank_bounded as bounded
from tools.free_stack_ablation import ndcg_returned, precision_at_10
from tools.free_stack_retrieval import load_grades
from tools.paper_retrieval_comparison import Work


class OracleRanker:
    """Orders candidates by the committed grade of the work each text came from."""

    instances: ClassVar[list[OracleRanker]] = []

    def __init__(self, model: str, *, model_type: str) -> None:
        self.model = model
        self.model_type = model_type
        self.asked: list[tuple[str, list[str]]] = []
        OracleRanker.instances.append(self)

    def rank(self, query: str, docs: list[str]) -> RankedResults:
        self.asked.append((query, docs))
        grades = _TEXT_GRADES
        order = sorted(range(len(docs)), key=lambda i: -grades.get(docs[i], 0))
        return RankedResults(
            [
                Result(Document(text=docs[i], doc_id=i), score=float(-position), rank=position)
                for position, i in enumerate(order)
            ],
            query=query,
            has_scores=True,
        )


_TEXT_GRADES: dict[str, int] = {}


def test_the_bounded_sample_is_measured_around_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bounded, "RerankerFactory", OracleRanker)
    monkeypatch.setattr(bounded, "OUT", tmp_path / "rerank.json")
    monkeypatch.setattr(bounded, "SAMPLE", 3)
    OracleRanker.instances.clear()
    marks = load_grades(bounded.GRADES)
    _TEXT_GRADES.clear()

    def remember(works: list[Work], query_id: str) -> None:
        for work in works:
            text = work.abstract or work.title or "(no text)"
            _TEXT_GRADES[text] = max(_TEXT_GRADES.get(text, 0), marks.get((query_id, work.key), 0))

    real_precision = precision_at_10

    def spying_precision(works: list[Work], table: dict[tuple[str, str], int], q: str) -> float:
        remember(works, q)
        return real_precision(works, table, q)

    monkeypatch.setattr(bounded, "precision_at_10", spying_precision)

    assert bounded.main() == 0

    report: dict[str, Any] = json.loads((tmp_path / "rerank.json").read_text(encoding="utf-8"))
    (ranker,) = OracleRanker.instances
    assert (ranker.model, ranker.model_type) == (bounded.MODEL, "cross-encoder")
    # Three queries per language, each shown at most the bound.
    assert len(ranker.asked) == 6
    assert all(len(docs) <= bounded.DEPTH for _query, docs in ranker.asked)

    import psutil
    import torch

    assert report["torch"] == str(torch.__version__)
    assert report["threads"] == torch.get_num_threads()
    assert report["cuda"] is torch.cuda.is_available()
    assert 0 < report["rss_after_load_mb"] <= psutil.virtual_memory().total / 2**20
    assert isinstance(report["per_candidate_ms_measured"], int)

    for language in ("en", "ar"):
        entry = report["results"][language]
        assert entry["queries"] == 3
        # Reordering the whole page cannot change precision over it.
        assert entry["precision_after"] == entry["precision_before"]
        assert entry["precision"]["difference"] == 0.0
        # An oracle ordering can only raise nDCG.
        assert entry["ndcg_after"] >= entry["ndcg_before"]
        assert entry["latency_p50_ms"] >= 0


def test_ndcg_of_nothing_relevant_is_zero() -> None:
    work = Work(
        key="doi:10.1/x",
        rank=0,
        title="t",
        abstract="",
        passage="",
        url="",
        doi="",
        authors=(),
        year=None,
        venue="",
        language="en",
    )
    assert ndcg_returned([work], {}, "en-01") == 0.0
    assert precision_at_10([], {}, "en-01") == 0.0
