"""§33.1 item 5's experiment: the arithmetic that turns rankings into the adoption decision.

**The decision rule is applied mechanically, so the arithmetic under it is the decision.** A
metric that reads a graded label as a binary one, an interval that resamples queries instead of
documents, or a rule that reads "not significantly worse" as "not worse" would each produce a
defensible-looking table and the wrong answer. These are the parts that can be checked without
a provider, and they are the parts a wrong result would come through.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import numpy as np
import pytest

from tools import pixel_retrieval
from tools.pixel_retrieval import (
    RANKING_DEPTH,
    VISUAL_MODEL,
    PageIndex,
    VisualClient,
    cluster_bootstrap,
    decide,
    dump_extraction,
    fuse,
    load_extraction,
    ndcg_at,
    pages_in_order,
    recall_at,
)

RELEVANT = {("book", 4): 2, ("book", 5): 1}


@pytest.mark.parametrize("tokens", [7, None, True])
async def test_visual_experiment_uses_current_contract_and_never_invents_usage(
    tokens: object,
) -> None:
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "model": VISUAL_MODEL,
                "data": [{"index": 0, "embedding": [0.5, 0.25]}],
                "usage": {"prompt_tokens": tokens},
            },
        )

    spend = AsyncMock()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
        client = VisualClient(http=http, key="test-key", spend=spend)
        message = {"role": "query", "content": [{"type": "text", "text": "Question"}]}
        if type(tokens) is int:
            result = await client.embed(message)
            assert list(result) == [0.5, 0.25]
            spend.record.assert_awaited_once()
            assert spend.record.call_args.args[0].input_tokens == 7
        else:
            with pytest.raises(ValueError, match="usage receipts"):
                await client.embed(message)
            spend.record.assert_not_awaited()
    assert str(requests[0].url) == "https://openrouter.ai/api/v1/embeddings"
    sent = json.loads(requests[0].content)
    assert sent["input_type"] == "search_query"
    assert sent["input"] == [{"content": message["content"]}]
    assert sent["dimensions"] == 2048


# ----------------------------------------------------------------------- the metrics ---


def test_recall_counts_the_relevant_pages_found_in_the_top_k() -> None:
    ranking = [("book", 9), ("book", 4), ("book", 7), ("book", 5)]

    assert recall_at(ranking, RELEVANT, 1) == 0.0
    assert recall_at(ranking, RELEVANT, 2) == 0.5
    assert recall_at(ranking, RELEVANT, 10) == 1.0


def test_a_query_with_no_relevant_page_scores_nothing_rather_than_raising() -> None:
    """It cannot arise from the manifest, and a zero here is the honest reading if it ever
    does: nothing was found because there was nothing to find."""
    assert recall_at([("book", 1)], {}, 10) == 0.0
    assert ndcg_at([("book", 1)], {}, 10) == 0.0


def test_ndcg_reads_the_grades_the_annotators_gave() -> None:
    """ViDoRe grades a page 1 or 2. Scored as if both were 1, an arm that puts the
    partially-relevant page first would look identical to one that leads with the answer."""
    best_first = [("book", 4), ("book", 5)]
    worst_first = [("book", 5), ("book", 4)]

    assert ndcg_at(best_first, RELEVANT, 10) == 1.0
    assert ndcg_at(worst_first, RELEVANT, 10) < 1.0


def test_a_perfect_ranking_scores_one_even_when_it_is_shorter_than_k() -> None:
    """The ideal ranking is the labels themselves, so nDCG is not penalised for a query that
    has fewer relevant pages than the cut-off."""
    assert ndcg_at([("book", 4), ("book", 5)], RELEVANT, 10) == 1.0


def test_a_ranking_that_finds_nothing_scores_zero() -> None:
    assert ndcg_at([("book", 1), ("book", 2)], RELEVANT, 10) == 0.0


# ------------------------------------------------------------------------- the fusion ---


def test_fusion_prefers_the_page_both_arms_found() -> None:
    """Reciprocal-rank fusion's whole point: agreement beats one arm's confidence.

    The shared page is second for each arm and first for neither, and it still wins — which
    is the hybrid's premise, that two weak agreeing signals are better evidence than one
    confident one.
    """
    text = [("book", 1), ("book", 7)]
    visual = [("book", 2), ("book", 7)]

    assert fuse([text, visual])[0] == ("book", 7)


def test_fusion_needs_no_weight_and_no_common_scale() -> None:
    """The arms' scores are a lexical/vector blend and a cosine; fusion reads only positions,
    which is why no weight is tuned on the evaluation itself."""
    one = [("book", 7), ("book", 1)]

    assert fuse([one, one]) == one


def test_a_page_only_one_arm_found_is_still_a_candidate() -> None:
    """Fusion adds candidates; an arm that alone finds the answer must still be able to
    contribute it, or the hybrid could only ever be as good as the intersection."""
    assert ("book", 9) in fuse([[("book", 1)], [("book", 9)]])


def test_a_passage_ranking_becomes_a_page_ranking_in_the_order_pages_first_appear() -> None:
    """The text arm ranks passages and several of them can be on one page; the experiment
    scores pages. Keeping the first appearance is what makes the two comparable."""
    passages = [("book", 5), ("book", 5), ("book", 2), ("book", 5)]

    assert pages_in_order(passages) == [("book", 5), ("book", 2)]


def test_a_passage_with_no_page_cannot_be_a_page_label() -> None:
    """A chunk whose page the parser could not report is not evidence about any page."""
    assert pages_in_order([("book", None), ("book", 3)]) == [("book", 3)]


# ------------------------------------------------------------------- the visual arm ---


def test_pages_are_ranked_by_cosine_rather_than_by_magnitude() -> None:
    """A long page yields a longer vector, and ranking by dot product would rank pages by
    how much text they carry."""
    index = PageIndex.of(
        {
            ("book", 1): np.array([1.0, 0.0], dtype=np.float32),
            ("book", 2): np.array([0.0, 9.0], dtype=np.float32),
            ("book", 3): np.array([1.0, 1.0], dtype=np.float32),
        }
    )

    assert index.rank(np.array([1.0, 0.0], dtype=np.float32)) == [
        ("book", 1),
        ("book", 3),
        ("book", 2),
    ]


def test_a_visual_ranking_is_kept_to_the_text_arm_s_own_depth() -> None:
    """Symmetry: fusing an unbounded ranking with a fifty-candidate one would let the visual
    arm contribute at depths the text arm was never asked for."""
    index = PageIndex.of(
        {("book", number): np.array([1.0, number], dtype=np.float32) for number in range(200)}
    )

    assert len(index.rank(np.array([1.0, 1.0], dtype=np.float32))) == RANKING_DEPTH


def test_pages_that_score_alike_keep_their_own_order() -> None:
    """Two identical pages — a blank verso in two books — must not reorder between runs, or
    the metric moves without the model moving."""
    index = PageIndex.of(
        {
            ("book", 1): np.array([1.0, 0.0], dtype=np.float32),
            ("book", 2): np.array([1.0, 0.0], dtype=np.float32),
        }
    )

    assert index.rank(np.array([1.0, 0.0], dtype=np.float32)) == [("book", 1), ("book", 2)]


# --------------------------------------------------------------------- the intervals ---


def test_the_interval_resamples_documents_rather_than_queries() -> None:
    """Queries over one book share its layout, its vocabulary and its annotator.

    With every query in one document there is nothing to resample: the interval collapses
    onto the observed mean. Resampling queries would report a confident-looking interval
    around a sample of one book.
    """
    mean, low, high = cluster_bootstrap([1.0, 0.0, 1.0, 0.0], ["book"] * 4)

    assert (mean, low, high) == (0.5, 0.5, 0.5)


def test_the_interval_widens_when_the_documents_disagree() -> None:
    """Four books, the same pooled mean, and two very different amounts of evidence.

    Where every book scores alike, which books are drawn cannot change the answer. Where two
    books are found every time and two never are, it can — and the interval has to say so, or
    a result that rests on which books happened to be chosen reads as settled.
    """
    books = ["a", "a", "b", "b", "c", "c", "d", "d"]
    alike = cluster_bootstrap([1.0, 0.0] * 4, books)
    polarised = cluster_bootstrap([1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0], books)

    assert alike[0] == polarised[0] == 0.5
    assert alike[2] - alike[1] == 0.0
    assert polarised[2] - polarised[1] > 0.5


def test_an_arm_with_nothing_to_score_reports_nothing() -> None:
    assert cluster_bootstrap([], []) == (0.0, 0.0, 0.0)


def test_the_interval_is_the_same_on_a_re_run() -> None:
    """A seeded bootstrap, because an adoption decision that changes between two runs of the
    same numbers is not a decision."""
    values, clusters = [1.0, 0.0, 1.0, 0.0], ["a", "a", "b", "b"]

    assert cluster_bootstrap(values, clusters) == cluster_bootstrap(values, clusters)


# ------------------------------------------------------------------- the decision ---


def _summary(pooled: dict[str, Any], **languages: dict[str, Any]) -> dict[str, Any]:
    metric = "ndcg@10"
    return {
        "pooled": {"fusion": {metric: {"minus_text": pooled}}},
        "by_language": {
            language: {"fusion": {metric: {"minus_text": entry}}}
            for language, entry in languages.items()
        },
    }


def test_a_significant_pooled_gain_in_both_languages_is_adopted() -> None:
    decision = decide(
        _summary(
            {"mean": 0.04, "ci95": [0.01, 0.07], "significant": True},
            en={"mean": 0.05, "ci95": [0.02, 0.08], "significant": True},
            ar={"mean": 0.02, "ci95": [-0.01, 0.05], "significant": False},
        )
    )

    assert decision["outcome"] == "adopt"


def test_a_gain_whose_interval_contains_zero_is_not_a_gain() -> None:
    decision = decide(
        _summary(
            {"mean": 0.04, "ci95": [-0.01, 0.09], "significant": False},
            en={"mean": 0.04, "ci95": [-0.01, 0.09], "significant": False},
            ar={"mean": 0.04, "ci95": [-0.01, 0.09], "significant": False},
        )
    )

    assert decision["outcome"] == "do_not_adopt"


def test_a_pooled_gain_bought_with_an_arabic_loss_is_not_adopted() -> None:
    """§22.1 makes the two languages equal. Pooled over a corpus that is mostly English, a
    real Arabic regression can hide inside a positive total."""
    decision = decide(
        _summary(
            {"mean": 0.03, "ci95": [0.01, 0.05], "significant": True},
            en={"mean": 0.08, "ci95": [0.05, 0.11], "significant": True},
            ar={"mean": -0.06, "ci95": [-0.10, -0.02], "significant": True},
        )
    )

    assert decision["outcome"] == "do_not_adopt"
    assert decision["languages_significantly_worse"] == ["ar"]


def test_a_language_that_is_worse_but_not_significantly_does_not_block_adoption() -> None:
    """The rule says significantly worse. Blocking on any negative point estimate would let
    noise in one half veto a measured gain."""
    decision = decide(
        _summary(
            {"mean": 0.05, "ci95": [0.02, 0.08], "significant": True},
            en={"mean": 0.07, "ci95": [0.04, 0.10], "significant": True},
            ar={"mean": -0.01, "ci95": [-0.05, 0.03], "significant": False},
        )
    )

    assert decision["outcome"] == "adopt"
    assert decision["languages_significantly_worse"] == []


# ----------------------------------------------------------------- the cached parse ---


class _Engine:
    """A stand-in OCR engine that counts what it is asked, and can be told to refuse."""

    name = "azure-document-intelligence"

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[int] = []
        self.fail = fail

    def available(self) -> bool:
        return True

    def handles_handwriting(self) -> bool:
        return False

    def recognise(self, images: Any, *, language: str | None = None) -> Any:
        from eulen.knowledge.geometry import Rect
        from eulen.knowledge.ingestion.parsers import (
            BlockKind,
            DocumentParseError,
            ParsedBlock,
            ParsedDocument,
            ParsedPage,
        )

        (image,) = images
        self.calls.append(image.number)
        if self.fail:
            raise DocumentParseError(self.name, "HttpResponseError (403)")
        return ParsedDocument(
            pages=(
                ParsedPage(
                    number=image.number,
                    confidence=0.91,
                    replacement_ratio=0.02,
                    blocks=(
                        ParsedBlock(
                            text="TORQUE LIMITS",
                            kind=BlockKind.TABLE,
                            page=image.number,
                            bbox=Rect(top=0.1, left=0.2, width=0.3, height=0.4),
                            confidence=0.88,
                        ),
                        ParsedBlock(text="unplaced", page=None, bbox=None),
                    ),
                ),
            ),
            engine=self.name,
            born_digital=False,
            page_count=1,
            warnings=("InvalidPage",),
        )


def _image(number: int, content: bytes = b"page-pixels") -> Any:
    from eulen.knowledge.ingestion.parsers import PageImage

    return PageImage(number=number, content=content, width=10, height=10)


def test_a_billed_page_is_never_billed_again(tmp_path: Any) -> None:
    """The credit discipline itself: the second read of the same page is the cache, not a call."""
    from tools.pixel_retrieval import CachedOcr, ocr_usage

    engine = _Engine()
    first = CachedOcr(engine, tmp_path).recognise((_image(4),))
    again = CachedOcr(engine, tmp_path).recognise((_image(4),))

    assert engine.calls == [4]
    assert again == first
    usage = ocr_usage(tmp_path)
    assert usage["billed_pages"] == 1
    assert usage["cost_usd"] == "0.0100"


def test_a_cached_page_keeps_every_field_the_engine_returned(tmp_path: Any) -> None:
    from tools.pixel_retrieval import CachedOcr

    live = CachedOcr(_Engine(), tmp_path).recognise((_image(4),))
    cached = CachedOcr(_Engine(), tmp_path).recognise((_image(4),))

    assert cached.pages == live.pages
    assert cached.warnings == ("InvalidPage",)
    assert cached.engine == "azure-document-intelligence"
    assert not cached.born_digital


def test_an_identical_image_reused_at_another_page_carries_that_page_s_number(
    tmp_path: Any,
) -> None:
    """A blank verso recurs; the engine stamps the page it read, so reuse must stamp its own."""
    from tools.pixel_retrieval import CachedOcr

    CachedOcr(_Engine(), tmp_path).recognise((_image(4),))
    reused = CachedOcr(_Engine(), tmp_path).recognise((_image(9),))

    page = reused.pages[0]
    assert page.number == 9
    assert [block.page for block in page.blocks] == [9, None]


def test_a_refused_page_is_ledgered_and_never_cached(tmp_path: Any) -> None:
    """A refusal must not become a cached blank page — and must be counted, unpriced."""
    from eulen.knowledge.ingestion.parsers import DocumentParseError
    from tools.pixel_retrieval import CachedOcr, ocr_usage

    with pytest.raises(DocumentParseError):
        CachedOcr(_Engine(fail=True), tmp_path).recognise((_image(4),))

    engine = _Engine()
    CachedOcr(engine, tmp_path).recognise((_image(4),))

    assert engine.calls == [4]
    usage = ocr_usage(tmp_path)
    assert (usage["billed_pages"], usage["failed_calls"]) == (1, 1)


def test_a_warning_on_every_page_is_reported_once(tmp_path: Any) -> None:
    from tools.pixel_retrieval import CachedOcr

    document = CachedOcr(_Engine(), tmp_path).recognise(
        (_image(1, b"a"), _image(2, b"b"), _image(3, b"c"))
    )

    assert document.warnings == ("InvalidPage",)
    assert document.page_count == 3


def test_the_cache_reports_the_engines_own_identity_and_capabilities(tmp_path: Any) -> None:
    """§32.44 makes availability a probe and §7.6 makes handwriting a declared capability, so
    the cache in front of the engine has to answer both on the engine's behalf rather than
    claiming either for itself."""
    from tools.pixel_retrieval import CachedOcr

    cached = CachedOcr(_Engine(), tmp_path)

    assert cached.name == "azure-document-intelligence"
    assert cached.available() is True
    assert cached.handles_handwriting() is False


def test_the_cache_sits_in_front_of_the_engine_exactly_once(tmp_path: Any) -> None:
    from types import SimpleNamespace

    from tools.pixel_retrieval import CachedOcr, with_cached_ocr

    pipeline = SimpleNamespace(_ocr=_Engine())
    with_cached_ocr(pipeline, tmp_path)
    with_cached_ocr(pipeline, tmp_path)

    assert isinstance(pipeline._ocr, CachedOcr)
    assert isinstance(pipeline._ocr.engine, _Engine)


def test_a_cached_extraction_carries_back_what_the_run_reads_from_it() -> None:
    """The cache exists so a re-run does not re-parse thousands of pages. What it stores has
    to be what the text arm's write and the visual arm's page text then read — a page number,
    its text, and each chunk's page and geometry — or a cached run measures something the
    first run did not.
    """
    from eulen.knowledge.geometry import Rect
    from eulen.knowledge.ingestion import registry
    from eulen.knowledge.ingestion.chunking import Chunk
    from eulen.knowledge.ingestion.parsers import ParsedBlock, ParsedDocument, ParsedPage
    from eulen.knowledge.ingestion.pipeline import Extraction
    from eulen.knowledge.ingestion.quality import QualityFlag

    entry = registry.by_mime("application/pdf")
    assert entry is not None
    original = Extraction(
        document=ParsedDocument(
            pages=(
                ParsedPage(number=1, confidence=0.97, blocks=(ParsedBlock(text="page one"),)),
                ParsedPage(number=2, confidence=None, blocks=()),
            ),
            engine="docling",
            born_digital=True,
            page_count=2,
        ),
        chunks=(
            Chunk(
                text="page one",
                order_index=0,
                page=1,
                bbox=Rect(top=0.1, left=0.2, width=0.3, height=0.4),
                quality_flags=(QualityFlag.LOW_EXTRACTION_CONFIDENCE,),
            ),
        ),
        entry=entry,
        source=b"",
        ocr_pages=(2,),
    )

    restored = load_extraction(dump_extraction(original))

    assert restored.document.engine == "docling"
    assert restored.document.born_digital is True
    assert restored.document.page_count == 2
    assert restored.ocr_pages == (2,)
    assert [page.number for page in restored.document.pages] == [1, 2]
    assert restored.document.pages[0].blocks[0].text == "page one"
    assert restored.document.pages[0].confidence == 0.97
    assert restored.chunks[0].page == 1
    assert restored.chunks[0].bbox == original.chunks[0].bbox
    assert restored.chunks[0].flag_values == original.chunks[0].flag_values


def test_only_the_registered_corpus_is_scored() -> None:
    documents = [
        pixel_retrieval.Document("kept", "en", "t", "book", Path("a.pdf"), "x", 3),
        pixel_retrieval.Document("rebuilt", "en", "t", "book", Path("b.pdf"), "y", 3),
    ]
    queries = [
        pixel_retrieval.Query("q1", "en", "text", (), {("kept", 1): 1}, "vidore"),
        pixel_retrieval.Query("q2", "en", "text", (), {("rebuilt", 1): 1}, "vidore"),
    ]

    kept, asked = pixel_retrieval.restricted_to(
        documents, queries, {"documents": [{"id": "kept"}], "queries": [{"id": "q1"}]}
    )

    assert [document.id for document in kept] == ["kept"]
    assert [query.id for query in asked] == ["q1"]


def test_a_query_whose_answer_was_skipped_is_not_scored() -> None:
    queries = [
        pixel_retrieval.Query("q1", "en", "text", (), {("kept", 1): 1}, "vidore"),
        pixel_retrieval.Query("q2", "en", "text", (), {("gone", 1): 1}, "vidore"),
    ]

    assert [query.id for query in pixel_retrieval.answerable_in(queries, {"kept"})] == ["q1"]


def test_a_query_answered_on_an_unread_page_is_not_scored() -> None:
    queries = [
        pixel_retrieval.Query("q1", "en", "text", (), {("kept", 1): 1}, "vidore"),
        pixel_retrieval.Query("q2", "en", "text", (), {("kept", 2): 1}, "vidore"),
    ]

    scored = pixel_retrieval.scoreable_queries(queries, {("kept", 2)})

    assert [query.id for query in scored] == ["q1"]


def test_no_engine_leaves_a_scanned_page_empty_and_in_place() -> None:
    from types import SimpleNamespace

    images = [SimpleNamespace(number=3), SimpleNamespace(number=7)]

    document = pixel_retrieval.NoReadingOcr().recognise(images)

    assert [page.number for page in document.pages] == [3, 7]
    assert all(page.blocks == () for page in document.pages)
