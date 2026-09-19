"""Tests for the four-arm ablation over one recorded retrieval campaign.

The fixtures are synthetic and small on purpose. Every property under test is a property of the
*derivation* — which provider order a concatenation uses, that fusion is the production
`fusion.fuse` rather than a lookalike, that an interval is the programme's own bootstrap — and
none of them needs a campaign's worth of works to be checked. The 200-query file is checked by
the tool's own reconstruction guard against the recorded arms, which is the check that can only
be run against real evidence.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

import tools.free_stack_ablation as fsa
from eulen.knowledge.external.fusion import fuse
from eulen.knowledge.external.materialise import ExternalCandidate
from eulen.knowledge.models import DocumentKind
from tools.free_stack_retrieval import Discovery, to_works
from tools.paper_retrieval_comparison import Work, paired

SEED = 20260919


def work(key: str, rank: int, *, language: str = "en") -> Work:
    """One recorded work, with the fields the derivation actually reads populated."""
    return Work(
        key=key,
        rank=rank,
        title=f"title of {key}",
        abstract=f"abstract of {key}",
        passage="",
        url=f"https://example.org/{key.replace(':', '_')}",
        doi="",
        authors=(),
        year=None,
        venue="",
        language=language,
    )


def record(
    arm: str,
    query_id: str,
    *,
    language: str = "en",
    per_provider: dict[str, list[Work]],
    works: list[Work] | None = None,
    failures: dict[str, str] | None = None,
) -> Discovery:
    """One discovery, as the raw file records it.

    `works` defaults to the concatenation of `per_provider` in the legacy declaration order,
    which is what the harness writes for the `before` arm — so a fixture is a faithful `before`
    record unless a test deliberately overrides the merged order.
    """
    flattened = [item for name in fsa.LEGACY_ORDER for item in per_provider.get(name, [])]
    deduped: list[Work] = []
    seen: set[str] = set()
    for item in flattened:
        if item.key in seen:
            continue
        seen.add(item.key)
        deduped.append(item)
    return Discovery(
        arm=arm,
        query_id=query_id,
        language=language,
        works=works if works is not None else deduped[:10],
        per_provider=per_provider,
        failures=failures or {},
    )


def overlapping_query(language: str = "en") -> tuple[Discovery, Discovery]:
    """A `before`/`after` pair whose two providers share one work.

    `openalex` returns `[x, y]` and `doaj` returns `[y, z]`. Concatenated in declaration order
    that is `[x, y, z]`; fused, `y` gains both providers' contributions and rises above `x`,
    which is the ordering difference the ablation attributes. With the English plan's declared
    weights (1.0 and 0.9) the fused keys are `[y, x, z]`, and that is what the `after` record
    is built to carry so the reconstruction check has something true to compare against.
    """
    x, y, z = (work(f"doi:10.1000/{name}", rank) for rank, name in enumerate(("x", "y", "z")))
    per_provider = {"doaj": [y, z], "openalex": [x, y]}
    before = record("before", "en-01", language=language, per_provider=per_provider)
    after = record(
        "after",
        "en-01",
        language=language,
        per_provider=per_provider,
        works=[y, x, z],
    )
    return before, after


# --------------------------------------------------------------------------------------
# Ordering
# --------------------------------------------------------------------------------------


def test_concatenation_follows_the_legacy_declaration_order() -> None:
    """`L0`/`L2` order providers as the legacy stack did, not as the raw dict happens to be."""
    openalex = work("doi:10.1000/a", 0)
    doaj = work("doi:10.1000/b", 0)
    item = record(
        "before",
        "en-01",
        per_provider={"doaj": [doaj], "openalex": [openalex]},
    )
    assert [w.key for w in fsa.rank(item, "concatenate")] == [openalex.key, doaj.key]


def test_concatenation_deduplicates_across_providers_and_stops_at_ten() -> None:
    """A work two providers both returned is one work, and the arm's depth is the harness's."""
    shared = work("doi:10.1000/shared", 0)
    filler = [work(f"doi:10.1000/f{index}", index) for index in range(12)]
    item = record(
        "before",
        "en-01",
        per_provider={"openalex": [shared, *filler], "doaj": [shared, *filler]},
    )
    ranked = fsa.rank(item, "concatenate")
    assert [w.key for w in ranked] == [shared.key, *(w.key for w in filler)][:10]


def test_fusion_is_the_production_fuse_with_the_declared_weights() -> None:
    """`L1`/`L3` must call `fusion.fuse`; a second rank-sum would be measuring this module."""
    before, _ = overlapping_query()
    ranked = {
        name: tuple(fsa.as_candidate(item) for item in works)
        for name, works in before.per_provider.items()
    }
    expected = [item.key for item in to_works(fuse(ranked, weights=fsa.declared_weights("en")))]
    assert [w.key for w in fsa.rank(before, "fused")] == expected


def test_fusion_promotes_a_work_two_providers_agree_on() -> None:
    """The consensus property, and the reason fusion is not a re-sort of the concatenation."""
    before, _ = overlapping_query()
    assert [w.key for w in fsa.rank(before, "concatenate")] == [
        "doi:10.1000/x",
        "doi:10.1000/y",
        "doi:10.1000/z",
    ]
    assert [w.key for w in fsa.rank(before, "fused")] == [
        "doi:10.1000/y",
        "doi:10.1000/x",
        "doi:10.1000/z",
    ]


def test_fused_arm_reproduces_the_recorded_order_it_was_derived_from() -> None:
    """The reconstruction check: a derived `L3` equals the recorded `after`, key for key."""
    _, after = overlapping_query()
    assert [w.key for w in fsa.rank(after, "fused")] == [w.key for w in after.works]


def test_declared_weights_come_from_the_routing_table() -> None:
    """The weights are read from `plans`, so there is no second copy to drift.

    Every weight is `1.0`. The first version graded the providers by corpus kind — 0.9 for DOAJ
    down to 0.5 for Springer — which did not down-weight them, it eliminated them: a provider's
    rank-1 work scores `weight / (K + 1)`, so against a weight-`1.0` provider filling ten
    positions a lower-weighted provider's *best* result only reaches the page when
    `weight > 70/61`. Measured, PubMed filled 0.00 of the English top ten and the fused order was
    OpenAlex's own order in 8.82 of ten slots. Equalising the weights made fusion rank-fair, and
    English nDCG@10 became statistically established where it had not been.
    """
    assert fsa.declared_weights("en")["openalex"] == 1.0
    assert fsa.declared_weights("en")["doaj"] == 1.0
    assert set(fsa.declared_weights("en").values()) == {1.0}
    # The Arabic plan names three providers, not six. PubMed, Springer and arXiv are not asked an
    # Arabic question because, asked in translated English terms, they answered at 3.4%, 3.0% and
    # unmeasurably — and under rank-fair fusion their volume displaced the Arabic evidence that
    # worked. Measured on the same 50 questions: 0.289 with OpenAlex alone, 0.357 with Crossref
    # added, 0.213 with all four translated providers.
    assert set(fsa.declared_weights("ar")) == {"openalex", "doaj", "crossref"}
    assert set(fsa.declared_weights("ar").values()) == {1.0}


def test_as_candidate_carries_the_recorded_key_as_its_identity() -> None:
    """The recorded `key` is `key_of`'s output, so re-applying `key_of` must be a no-op."""
    item = fsa.as_candidate(work("doi:10.1000/a", 0))
    assert isinstance(item, ExternalCandidate)
    assert item.canonical_id == "doi:10.1000/a"
    assert item.kind is DocumentKind.PAPER


# --------------------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------------------


def test_precision_divides_by_the_works_returned() -> None:
    """Item 6's denominator: two works returned with one relevant is 0.5, not 0.1."""
    grades = {("en-01", "doi:10.1000/a"): 3, ("en-01", "doi:10.1000/b"): 1}
    works = (work("doi:10.1000/a", 0), work("doi:10.1000/b", 1))
    assert fsa.precision_at_10(works, grades, "en-01") == pytest.approx(0.5)


def test_precision_is_zero_when_the_arm_returned_nothing() -> None:
    """An empty arm is not a perfect score; the ratio is undefined without a denominator."""
    assert fsa.precision_at_10((), {}, "en-01") == 0.0


def test_precision_treats_an_ungraded_work_as_not_relevant() -> None:
    """A pair with no grade is evidence that does not exist, not evidence of relevance."""
    grades = {("en-01", "doi:10.1000/a"): 3}
    works = (work("doi:10.1000/a", 0), work("doi:10.1000/unseen", 1))
    assert fsa.precision_at_10(works, grades, "en-01") == pytest.approx(0.5)


def test_pool_ideal_ndcg_is_one_for_the_ideal_ordering() -> None:
    """An arm that returned the pool's best ten, best first, scores exactly 1.0."""
    grades = {("en-01", f"doi:10.1000/{name}"): grade for name, grade in (("a", 3), ("b", 2))}
    works = (work("doi:10.1000/a", 0), work("doi:10.1000/b", 1))
    assert fsa.ndcg_at_10(works, grades, "en-01", ("doi:10.1000/b", "doi:10.1000/a")) == (
        pytest.approx(1.0)
    )


def test_ndcg_does_not_exceed_one_when_the_arm_is_shorter_than_the_ideal() -> None:
    """The ideal is the pool's best ten, not the pool's first ten — the bug this guards."""
    grades = {
        ("en-01", f"doi:10.1000/{name}"): grade for name, grade in (("a", 1), ("b", 2), ("c", 3))
    }
    works = (work("doi:10.1000/a", 0),)
    score = fsa.ndcg_at_10(
        works, grades, "en-01", ("doi:10.1000/a", "doi:10.1000/b", "doi:10.1000/c")
    )
    assert 0.0 < score < 1.0


def test_ndcg_is_zero_when_nothing_returned_is_relevant() -> None:
    """No gain anywhere in the ranking is not a neutral result; it is zero."""
    grades = {("en-01", "doi:10.1000/a"): 0, ("en-01", "doi:10.1000/b"): 3}
    works = (work("doi:10.1000/a", 0),)
    assert fsa.ndcg_at_10(works, grades, "en-01", ("doi:10.1000/b",)) == 0.0


def test_self_ideal_ndcg_is_degenerate_and_the_pool_ideal_is_not() -> None:
    """Why the pool ideal is the headline: one relevant work of one scores 1.0 against itself."""
    grades = {("en-01", "doi:10.1000/a"): 3, ("en-01", "doi:10.1000/b"): 3}
    works = (work("doi:10.1000/a", 0),)
    assert fsa.ndcg_at_10(works, grades, "en-01", tuple(w.key for w in works)) == pytest.approx(1.0)
    assert fsa.ndcg_at_10(works, grades, "en-01", ("doi:10.1000/a", "doi:10.1000/b")) < 1.0


# --------------------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------------------


def test_interval_is_the_programme_bootstrap_against_a_zero_baseline() -> None:
    """A single arm's interval must be item 6's `paired`, not a second resampler."""
    values = [0.1, 0.4, 0.7, 0.2, 0.5]
    expected = paired(values, [0.0] * len(values), random.Random(SEED))
    assert fsa.interval(values) == {
        "mean": expected["difference"],
        "low": expected["low"],
        "high": expected["high"],
    }


def test_difference_is_seeded_independently_of_call_order() -> None:
    """Each contrast gets its own seeded generator, so one interval cannot shift another."""
    left = [0.9, 0.8, 0.7]
    right = [0.1, 0.2, 0.3]
    first = fsa.difference(left, right)
    _ = fsa.difference([0.0, 1.0, 0.0], [0.5, 0.4, 0.3])
    assert fsa.difference(left, right) == first
    assert first["difference"] == pytest.approx(0.6)


def test_excludes_zero_is_the_materiality_rule() -> None:
    """The pre-registered rule, stated once so no caller re-implements the sign test."""
    assert fsa.excludes_zero({"difference": 0.1, "low": 0.02, "high": 0.2, "n": 10.0})
    assert fsa.excludes_zero({"difference": -0.1, "low": -0.2, "high": -0.02, "n": 10.0})
    assert not fsa.excludes_zero({"difference": 0.1, "low": -0.02, "high": 0.2, "n": 10.0})


# --------------------------------------------------------------------------------------
# Derivation, checks and degeneracy
# --------------------------------------------------------------------------------------


def campaign_from(*records: Discovery) -> fsa.Campaign:
    """A `Campaign` over hand-built records, bypassing the raw file's completeness guard."""
    return fsa.Campaign(header={"_set": "fixture"}, records=list(records))


def test_candidate_pool_is_the_union_of_both_recorded_arms() -> None:
    """The widest set any derived arm can rank — the pool the grader judged."""
    before, after = overlapping_query()
    pool = fsa.candidate_pool(campaign_from(before, after))
    assert set(pool["en-01"]) == {"doi:10.1000/x", "doi:10.1000/y", "doi:10.1000/z"}


def test_reconstruction_confirms_a_faithful_fixture() -> None:
    """`L0` and `L3` reproduce their recorded arms when the fixture is coherent."""
    before, after = overlapping_query()
    campaign = campaign_from(before, after)
    outputs = fsa._arm_rank_outputs(campaign)
    check = fsa._reconstruction(campaign, outputs)
    assert check["L0"] == {
        "compared_against": "before",
        "queries_in_campaign": 1,
        "queries_compared": 1,
        "exact_matches": 1,
        "mismatches": [],
    }
    assert check["L3"]["queries_compared"] == 1
    assert check["L3"]["exact_matches"] == 1
    assert check["L3"]["mismatches"] == []


def test_reconstruction_reports_a_mismatch_rather_than_hiding_it() -> None:
    """A reconstruction that does not reproduce the recorded arm must say so."""
    _, after = overlapping_query()
    tampered = record(
        "after",
        "en-01",
        per_provider=after.per_provider,
        works=[after.works[1], after.works[0], after.works[2]],
    )
    campaign = campaign_from(tampered)
    outputs = fsa._arm_rank_outputs(campaign)
    check = fsa._reconstruction(campaign, outputs)
    assert check["L3"]["exact_matches"] == 0
    assert check["L3"]["mismatches"][0]["first_difference"] == 0


def test_degeneracy_flag_fires_when_an_arm_returns_nothing() -> None:
    """The stated rule: no works on most queries, or an empty input on most queries."""
    empty = record("before", "en-01", per_provider={"openalex": [], "doaj": []}, works=[])
    after = record("after", "en-01", per_provider={"openalex": [work("doi:10.1000/a", 0)]})
    campaign = campaign_from(empty, after)
    outputs = fsa._arm_rank_outputs(campaign)
    degeneracy = fsa._degeneracy(campaign, outputs, fsa.candidate_pool(campaign), {})
    assert degeneracy["L0"]["en"]["degenerate"] is True
    assert degeneracy["L0"]["en"]["queries_with_empty_input"] == 1
    assert degeneracy["L3"]["en"]["degenerate"] is False


def test_provider_failure_is_counted_apart_from_an_empty_answer() -> None:
    """A provider that raised is not a provider that said "nothing found"."""
    item = record(
        "before",
        "en-01",
        per_provider={"openalex": [work("doi:10.1000/a", 0)]},
        failures={"doaj": "ProviderRejectedError"},
    )
    contributions = fsa._contributions(campaign_from(item))
    assert contributions["before"]["en"]["doaj"]["failed"] == 1
    assert contributions["before"]["en"]["doaj"]["empty"] == 0
    assert contributions["before"]["en"]["openalex"]["with_works"] == 1
    assert fsa._failure_classes(campaign_from(item))["before"]["en"]["doaj"] == {
        "ProviderRejectedError": 1
    }


def test_fusion_effect_counts_reordering_and_corroboration() -> None:
    """The diagnostic that explains a null fusion effect must see both its inputs."""
    before, after = overlapping_query()
    campaign = campaign_from(before, after)
    outputs = fsa._arm_rank_outputs(campaign)
    effect = fsa._fusion_effect(campaign, outputs)
    assert effect["en"]["L0->L1"] == {
        "queries": 1,
        "identical_order": 0,
        "identical_top_ten_set": 1,
    }
    assert effect["en"]["L2->L3"] == {
        "queries": 1,
        "identical_order": 0,
        "identical_top_ten_set": 1,
    }
    assert effect["en"]["before"]["mean_distinct_candidates"] == 3.0
    assert effect["en"]["before"]["mean_corroborated_candidates"] == 1.0
    assert effect["en"]["before"]["queries_with_corroboration"] == 1


def test_build_report_is_deterministic() -> None:
    """Two builds of the same evidence differ only in the timestamp they are stamped with."""
    before, after = overlapping_query()
    campaign = campaign_from(before, after)
    grades = {
        ("en-01", "doi:10.1000/x"): 3,
        ("en-01", "doi:10.1000/y"): 2,
        ("en-01", "doi:10.1000/z"): 0,
    }
    first = fsa.build_report(campaign, grades)
    second = fsa.build_report(campaign, grades)
    drop = {key: value for key, value in first.items() if key != "_at"}
    assert json.dumps(drop, sort_keys=True) == json.dumps(
        {key: value for key, value in second.items() if key != "_at"}, sort_keys=True
    )


def test_build_report_decomposes_the_gain_as_paired_differences() -> None:
    """The decomposition block must be the paired contrasts it claims to be, per language."""
    before, after = overlapping_query()
    campaign = campaign_from(before, after)
    grades = {
        ("en-01", "doi:10.1000/x"): 2,
        ("en-01", "doi:10.1000/y"): 3,
        ("en-01", "doi:10.1000/z"): 0,
    }
    document = fsa.build_report(campaign, grades)
    decomposition = document["decomposition"]["en"]
    assert decomposition["both"]["precision"] == document["differences"]["en"]["L3-L0"]["precision"]
    assert (
        decomposition["construction_at_legacy_ordering"] == document["differences"]["en"]["L2-L0"]
    )
    assert decomposition["fusion_at_legacy_construction"] == document["differences"]["en"]["L1-L0"]


# --------------------------------------------------------------------------------------
# The completeness guard
# --------------------------------------------------------------------------------------


def payload(item: Discovery) -> dict[str, Any]:
    """One record as the raw file serialises it."""
    return {
        "arm": item.arm,
        "query_id": item.query_id,
        "language": item.language,
        "works": [
            {
                "key": w.key,
                "rank": w.rank,
                "title": w.title,
                "abstract": w.abstract,
                "passage": w.passage,
                "url": w.url,
                "doi": w.doi,
                "authors": list(w.authors),
                "year": w.year,
                "venue": w.venue,
                "language": w.language,
            }
            for w in item.works
        ],
        "calls": item.calls,
        "errors": item.errors,
        "latency_ms": item.latency_ms,
        "per_provider": {
            name: [
                {
                    "key": w.key,
                    "rank": w.rank,
                    "title": w.title,
                    "abstract": w.abstract,
                    "passage": w.passage,
                    "url": w.url,
                    "doi": w.doi,
                    "authors": list(w.authors),
                    "year": w.year,
                    "venue": w.venue,
                    "language": w.language,
                }
                for w in works
            ]
            for name, works in item.per_provider.items()
        },
        "failures": item.failures,
    }


def write_raw(path: Path, records: list[Discovery]) -> None:
    """A raw file with one header line and the given records."""
    lines = [json.dumps({"_set": "fixture", "_limit": 10})]
    lines.extend(json.dumps(payload(item), ensure_ascii=False) for item in records)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_load_campaign_accepts_a_complete_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A file whose record count matches the constant and whose records carry input parses."""
    monkeypatch.setattr(fsa, "RECORDS", 1)
    before, _ = overlapping_query()
    path = tmp_path / "raw.jsonl"
    write_raw(path, [before])
    campaign = fsa.load_campaign(path)
    assert campaign.query_ids == ["en-01"]
    assert campaign.records[0].per_provider["openalex"][0].key == "doi:10.1000/x"


def test_load_campaign_refuses_a_partially_written_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A short file is the campaign mid-write, and no arm may be derived from it."""
    monkeypatch.setattr(fsa, "RECORDS", 1)
    path = tmp_path / "raw.jsonl"
    path.write_text(json.dumps({"_set": "fixture"}) + "\n", encoding="utf-8")
    with pytest.raises(fsa.CampaignNotReadyError):
        fsa.load_campaign(path)


def test_load_campaign_refuses_a_record_without_per_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The count can be right while the field the whole ablation reads is missing."""
    monkeypatch.setattr(fsa, "RECORDS", 1)
    before, _ = overlapping_query()
    body = payload(before)
    body["per_provider"] = {}
    path = tmp_path / "raw.jsonl"
    path.write_text(
        json.dumps({"_set": "fixture"}) + "\n" + json.dumps(body) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(fsa.CampaignNotReadyError):
        fsa.load_campaign(path)
