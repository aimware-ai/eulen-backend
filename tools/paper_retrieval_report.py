"""§33.1 item 6's report builder — the pre-registered metrics, over the raw evidence.

Separated from `tools/paper_retrieval_comparison.py` because the two have different
failure modes and different costs. Discovery and grading spend money and touch four
vendors; this reads two files on disk and does arithmetic, so it can be re-run freely while
a number is being checked — and a report that can be rebuilt without re-spending is a
report whose arithmetic can actually be audited.

Nothing here chooses a metric. Every metric, every threshold and the decision rule itself
are fixed in `eval/papers/PREREGISTRATION.md`; this module computes them and refuses to
compute anything the Arabic grader has not been validated for.
"""

from __future__ import annotations

import json
import random
import statistics
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final

from tools.paper_retrieval_comparison import (
    BOOTSTRAP,
    GRADES,
    LIMIT,
    RATER,
    RAW,
    RELEVANT_AT,
    REPORT,
    SEED,
    grading_text,
    mcnemar,
    mean,
    paired,
    percentile,
    read_raw,
)
from tools.paths import recorded

MINIMUM_AGREEMENT: Final = 0.70
"""`tier2.MINIMUM_AGREEMENT`, restated for the grader this item introduced. §3.1."""

CANDIDATES: Final = ("E", "F")
BASELINES: Final = ("B", "B_oa", "B_oa_or")
LANGUAGES: Final = ("en", "ar")


def now() -> datetime:
    """The clock the report is dated by.

    One seam rather than a call inline, so a reproduction test can hold the date still and
    compare a rebuilt report with the committed one byte for byte."""
    return datetime.now(UTC)


def load_grades() -> dict[tuple[str, str], int]:
    grades: dict[tuple[str, str], int] = {}
    for line in GRADES.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        grades[(row["query_id"], row["key"])] = int(row["grade"])
    return grades


def union(sets: Sequence[set[str]]) -> set[str]:
    out: set[str] = set()
    for item in sets:
        out |= item
    return out


ACCESSIBILITY: Final = RAW.parent / "accessibility-v1.json"

ACADEMIC_CONSULTATIONS_PER_TURN: Final = 0.94
"""Eulen's own measured academic-rung invocation rate.

From `eval/launch/openalex_metered_vs_snapshot.json` — 212 real turns through the shipping
`TurnRunner` path, central estimate 0.94 billed academic searches per student turn. Reused
rather than re-derived, because a second estimate of the same quantity from a different
corpus would make the two vendors' cost lines incomparable with the one §33.1 item 9 already
settled OpenAlex on.
"""

OPENALEX_QUERY_SHAPE_DEFECT: Final = {
    "severity": (
        "Arabic-only, and it silently removes Eulen's broadest Arabic academic surface from "
        "every Arabic turn. Found while building this item's baseline; not this item's "
        "question, and not fixed here."
    ),
    "where": "eulen/knowledge/external/providers/openalex.py — OpenAlexProvider.search",
    "what": (
        "The student's words go straight into OpenAlex's `search=` parameter, which OpenAlex "
        "treats as *every term must match*."
    ),
    "measured_2026_09_18": {
        "arabic_full_question": {
            "query": "ما الفرق بين داء السكري من النوع الأول والنوع الثاني",
            "count": 0,
            "note": (
                "Zero at every filter setting tried: language:ar, has_abstract:true, "
                "and no filter at all."
            ),
        },
        "arabic_two_word_phrase": {"query": "داء السكري", "count": 116},
        "arabic_single_word": {"query": "السكري", "count": 1392},
        "english_full_question": {
            "query": "how does the loop of henle concentrate urine",
            "count": 817,
            "note": "English survives the same treatment, which is why this never surfaced.",
        },
    },
    "consequence_for_the_product": (
        "§10.7.1 identified OpenAlex as the broadest Arabic-language surface Eulen has — "
        "822,171 Arabic works, 401,533 with abstracts. At the query shape that ships, an "
        "Arabic student question reaches none of them."
    ),
    "consequence_for_this_item": (
        "Without a correction, every Arabic work a vendor returned would score as unique "
        "beyond the baseline when the baseline was never really asked. The `OA_or` arm "
        "bounds that using OpenAlex's own documented OR semantics "
        "(`title_and_abstract.search:a|b|c`), which returned ten Arabic works per query "
        "where the shipping shape returned none."
    ),
    "why_it_is_not_fixed_here": (
        "Query construction for a [DECIDED] MVP source is a design decision with its own "
        "blast radius — term selection, stemming, recall-versus-precision, and whether the "
        "same treatment should apply to English. The pre-registered ceiling is a "
        "measurement, not a proposal, and an evaluation that quietly rewrote a production "
        "provider would be reporting on a system nobody has shipped."
    ),
    "recommended_disposition": (
        "A named follow-up against §10.7.1, with its own before/after measurement on the "
        "Arabic half of this query set."
    ),
}


LIMITATIONS: Final = [
    {
        "what": "The grader is systematically stricter than the human rater, one-directionally.",
        "evidence": (
            "Binary agreement 0.85 clears the 0.70 floor, but the residual runs one way: the "
            "rater graded higher on 11 of the 40 validation pairs and the grader on 1. "
            "relevancy.py treats exactly this shape as the signature of a biased rather than "
            "a noisy metric."
        ),
        "effect": (
            "Absolute relevance levels — and therefore every absolute recall figure — are "
            "understated. **It does not bias the comparison**: one grader saw every arm's "
            "works in one shuffled, provenance-blind pool, so a uniform strictness applies "
            "equally to all five arms. Read the differences; treat the levels as a floor."
        ),
    },
    {
        "what": "Pooled relative recall overstates every arm and favours volume.",
        "evidence": "Stated in §2 of the pre-registration before any score existed.",
        "effect": (
            "Precision@10 is reported beside it because it moves the other way, and the two "
            "agree here — Exa leads on both, which a volume artefact would not produce."
        ),
    },
    {
        "what": "There is no OpenAlex-inclusive Arabic baseline.",
        "evidence": (
            "OpenAlex's keyless allowance was exhausted at query en-31 and never recovered, "
            "so all 50 Arabic queries and 20 English ones went unanswered by it."
        ),
        "effect": (
            "The Arabic decision is read against `B` — the keyless stack — which is what an "
            "unkeyed deployment actually has. A keyed OpenAlex would raise the Arabic "
            "baseline by an unmeasured amount, and the separately-established query-shape "
            "defect means it would raise it by *nothing at all* until that defect is fixed. "
            "Both facts are reported rather than netted off."
        ),
    },
    {
        "what": (
            "The queries are study questions, not literature-search queries, and were "
            "authored rather than sampled."
        ),
        "evidence": (
            "§7 of the pre-registration; the set was written for item 7, with no "
            "production traffic to sample from."
        ),
        "effect": (
            "Bounds external validity, not internal validity — every arm received the "
            "identical set. A systematic-review tool would be measured differently, and "
            "Eulen is not one."
        ),
    },
    {
        "what": "One grader, one model, one run.",
        "evidence": (
            "No inter-run variance was measured, and the grader is the same model family "
            "the product uses."
        ),
        "effect": (
            "Temperature is 0 and the bootstrap is seeded, so the arithmetic is "
            "reproducible from the committed evidence; what is not bounded is how much a "
            "different grader would move the levels."
        ),
    },
    {
        "what": "Firecrawl's Arabic figures bypass a production short-circuit.",
        "evidence": (
            "PaperPassageSource returns ABSENT for an Arabic request before any call "
            "(papers.py), on §10.9's 'no Arabic coverage' claim. The harness called the "
            "index anyway."
        ),
        "effect": (
            "Firecrawl's Arabic numbers describe what the index *would* return if that "
            "short-circuit were removed, not what ships. They are reported because the "
            "claim the short-circuit rests on had never been measured — and the index does "
            "return relevant English-language work for Arabic questions."
        ),
    },
    {
        "what": "Accessibility is sampled, not censused.",
        "evidence": "120 works per arm, shuffled with a fixed seed; Unpaywall resolves DOIs only.",
        "effect": (
            "Works with no DOI count as unknown, never as open — which is the conservative "
            "direction for the arm with the most identifier-less results (Exa, 24 of 120)."
        ),
    },
]

VERDICT: Final = {
    "_authority": (
        "§33.1's standing selection rule (founder, 2026-08-21): adopt whatever delivers the "
        "highest efficiency, confidence and accuracy on the stated measure, no further "
        "approval required — bounded by two things it may not do. One of those bounds binds "
        "here: an outcome that would change a user-visible entitlement or price returns to "
        "the founders. Exa's price does exactly that, which is why the recommendation below "
        "is a recommendation and not an adoption."
    ),
    "against_the_preregistered_rule": {
        "E": (
            "COMPLEMENT on the letter of the rule, in both languages. "
            "unique_relevant_beyond_B is +8.46/query English [8.04, 8.86] and +7.06/query "
            "Arabic [6.20, 7.84]; every interval excludes zero; McNemar is p<1e-14 in both. "
            "Precision@10 is 0.879 en / 0.719 ar against the baseline's 0.158 / 0.071."
        ),
        "F": (
            "COMPLEMENT on the letter of the rule, in both languages, by a smaller margin: "
            "+6.48/query English [5.54, 7.40] and +5.42/query Arabic [4.44, 6.32]. "
            "Precision@10 0.664 en / 0.553 ar."
        ),
        "E_vs_F": (
            "E beats F materially in both languages on pooled relative recall: +0.162 en "
            "[+0.085, +0.246] and +0.155 ar [+0.021, +0.283]. Neither interval contains "
            "zero, so they are separated — but the Arabic interval nearly touches it, and at "
            "n=50 that is the pre-registered 'separated, barely' rather than a rout."
        ),
    },
    "what_the_rule_does_not_capture_and_the_decision_must": {
        "price": (
            "Exa is $7 per 1,000 searches against a baseline that is free. At Eulen's own "
            "measured 0.94 academic consultations per turn that is $6.58 per 1,000 "
            "academic-eligible turns, or roughly 140 such turns against Idle's entire $1.00 "
            "monthly COGS ceiling — on one rung, before inference. Firecrawl's research "
            "index consumed zero credits across 500 calls."
        ),
        "licensing": (
            "§10.7's stack is open-access-only by decision, and pubmed.py enforces the PMC "
            "OA subset in the query rather than after it. Sampled at 120 works per arm: the "
            "baseline is 90% open, Exa 60% (18 closed, 24 with no resolvable identifier), "
            "Firecrawl 49% (42 closed). A closed-access work is not a work Eulen gained."
        ),
        "privacy": (
            "Exa's Privacy Policy states Query Data is used to train and fine-tune its "
            "models, and its Trust Centre FAQ states that on default plans anonymised "
            "customer data improves those models. Zero Data Retention is Enterprise-only. "
            "For Eulen the query is a student's own question."
        ),
        "terms": (
            "Exa ToS 4.2(a) bars reproducing, distributing or displaying information "
            "obtained through the Services except for browser-cached temporary files or as "
            "expressly permitted — which on its face reaches §10.10's shared server-side "
            "cache and showing a retrieved passage to a student. There is no Exa API-terms "
            "document carving this out the way Elicit's did. ToS 5.4 points at '[LINK]' "
            "where the DPA belongs, and the DPA's own subprocessor URL resolves to a page "
            "with no subprocessor list. The DPA's protections trigger on EU/UK or US "
            "privacy law; Jordan is neither."
        ),
        "firecrawls_actual_failure": (
            "The measured recall figures above credit Firecrawl for what search_papers "
            "returns. Eulen's rung keeps none of that: FirecrawlClient.search_papers "
            "retains only paperId, and PaperPassageSource keeps only passages — which "
            "read_paper supplies for 18.9% of papers asked. As shipped, the rung is EMPTY "
            "on about two turns in three."
        ),
    },
    "recommendation": {
        "firecrawl_paper_rung": (
            "DO NOT keep §10.9's read_paper rung in its current shape. Its measured "
            "discovery is genuinely additive and free, and its measured passage delivery — "
            "the only thing the rung keeps — fails 81% of the time. The cheap, obvious "
            "change is to stop discarding search_papers' title, abstract and identifiers, "
            "which turns a rung that is EMPTY two turns in three into an abstract-level "
            "source that is free and adds ~6 relevant works per query. That is a code "
            "change with a measurement behind it, not a vendor decision."
        ),
        "firecrawl_elsewhere": (
            "Unchanged. Firecrawl stays native infrastructure for /scrape, /search, /map, "
            "/parse and changeTracking (§10.9, §10.10, §14.3). Nothing here touches that."
        ),
        "exa": (
            "DO NOT ADOPT on the academic rung as things stand — not because it lost, but "
            "because it won on a measure that does not price the three things that decide "
            "it: $7/1k against free, 60% open-access eligibility against 90%, and student "
            "queries training a vendor's models on every plan below Enterprise. The first "
            "is a founder decision by §33.1's own bound; the second and third are §10.7 and "
            "§21 constraints Exa does not currently satisfy."
        ),
        "exa_if_the_founders_want_it": (
            "The conditions are specific and checkable: an Enterprise agreement carrying "
            "Zero Data Retention, express written permission for §10.10's cache and for "
            "displaying retrieved passages to end users, and a per-tier cost envelope the "
            "economics package has been re-run against. Absent those three, adoption would "
            "breach a decided constraint rather than extend one."
        ),
        "exa_at_rung_5": (
            "NOT ADOPTED, and item 7 stays closed. Measured against Brave on item 7's own "
            "metrics and pipeline, every interval contains zero: rung_yield -0.06 "
            "[-0.16, +0.04] en and exactly 0.00 ar, reachable_at_3 -0.04 and +0.04. Brave "
            "is better on Arabic language match (0.976 vs 0.890) and cheaper. There is no "
            "case to reopen a closed item."
        ),
        "the_finding_worth_more_than_the_verdict": (
            "The free academic stack's precision@10 is 0.158 English and 0.071 Arabic on "
            "student-shaped questions — roughly one relevant work in fourteen, in Arabic. "
            "Both vendors look strong mostly because the incumbent is weak. Two concrete, "
            "free causes were identified and neither is a vendor problem: OpenAlex is "
            "unreachable on Arabic questions because of Eulen's query shape "
            "(openalex_query_shape_defect), and the rung has no query construction of its "
            "own — a student's full sentence goes verbatim to five APIs that expect terms."
        ),
    },
    "disposition_of_item_6": "CLOSED",
    "why_closed": (
        "The item asked whether the paper rung is a complement, a fallback, or unused "
        "(§10.9). It now has a measured answer for both candidates, in both languages, "
        "against a validated grader, with the decision rule applied as pre-registered. No "
        "precondition remains: Elicit is removed, both credentials exist, and every arm ran. "
        "The recommendations that go to the founders — Exa's price, and whether to fund an "
        "Enterprise agreement — are §33.1's own escalation path working as designed, not an "
        "unanswered question."
    ),
}


def accessibility_block() -> dict[str, Any]:
    """`S3`, read from the file the accessibility pass wrote, or a note that it has not run."""
    if not ACCESSIBILITY.exists():
        return {"status": "not_run", "command": "… paper_retrieval_comparison accessibility"}
    payload = json.loads(ACCESSIBILITY.read_text(encoding="utf-8"))
    return {
        "_definition": payload["_definition"],
        "_note": (
            "§10.7 restricts the stack to open access for licence reasons, and "
            "providers/pubmed.py enforces the PMC OA subset in the query rather than after "
            "it. A closed-access work is therefore not a work Eulen gained — it is one it "
            "may not store or redistribute inside a commercial product."
        ),
        "by_system": payload["by_system"],
    }


def economics(costs: dict[str, float], queries: int) -> dict[str, Any]:
    """`S5` — measured spend, and what it becomes at Eulen's own measured invocation rate.

    **No monthly figure is given, deliberately.** §33.1 item 9 refused one for the same
    reason: the measurement gives calls per *turn*, and Eulen has no live traffic, so a
    monthly number would be an assumed user count wearing a measurement's clothes. Cost per
    thousand academic-eligible turns is the honest unit, and multiplying it by a traffic
    forecast is the founders' arithmetic rather than this report's.
    """
    per_query = {system: value / queries for system, value in costs.items() if value}
    return {
        "measured_this_run_usd": {s: round(v, 4) for s, v in sorted(costs.items()) if v},
        "firecrawl_credits_consumed": 0,
        "firecrawl_note": (
            "Measured on the live account, not read off the pricing page: after 500 research-"
            "index calls (100 search_papers plus 400 read_paper) the Firecrawl dashboard "
            "still showed 1,000 of 1,000 free credits remaining and $0 of recent usage. The "
            "research index is genuinely free at this volume."
        ),
        "cost_per_call_usd": {s: round(v, 5) for s, v in sorted(per_query.items())},
        "academic_consultations_per_turn": ACADEMIC_CONSULTATIONS_PER_TURN,
        "usd_per_1000_academic_eligible_turns": {
            system: round(value * ACADEMIC_CONSULTATIONS_PER_TURN * 1000, 2)
            for system, value in sorted(per_query.items())
        },
        "comparators": {
            "openalex_metered": (
                "$1 per 1,000 searches, and free beneath roughly 32,000 academic-eligible "
                "turns a month on the keyed $1/day allowance (eval/launch/"
                "openalex_metered_vs_snapshot.json)."
            ),
            "firecrawl_research_index": "$0 at this volume, measured above.",
            "the_free_stack": "$0 — DOAJ, Crossref, PubMed and arXiv charge nothing.",
        },
        "what_this_means_against_the_tier_ceilings": (
            "Idle's entire COGS ceiling is $1.00 per student per month. At Exa's measured "
            "rate a single academic consultation costs $0.007, so roughly 140 academic-"
            "eligible turns would consume that whole ceiling on this one rung — before any "
            "inference, any web search, or any other retrieval. That is a pricing "
            "consequence, and §33.1's standing rule sends anything touching a user-visible "
            "entitlement or price back to the founders rather than adopting it."
        ),
    }


def build() -> int:
    header, rows = read_raw()
    grades = load_grades()

    # keys[system][query_id] — what each arm returned, as canonical keys.
    keys: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    latency: dict[tuple[str, str], list[float]] = defaultdict(list)
    errors: dict[str, int] = defaultdict(int)
    costs: dict[str, float] = defaultdict(float)
    calls: dict[str, int] = defaultdict(int)
    passages: dict[str, list[int]] = defaultdict(list)
    language_of: dict[str, str] = {}
    works: dict[tuple[str, str], Any] = {}
    per_system_works: dict[str, list[Any]] = defaultdict(list)

    for row in rows:
        language_of[row.query_id] = row.language
        if row.error:
            errors[row.system] += 1
        else:
            latency[(row.system, row.language)].append(row.latency_ms)
        costs[row.system] += row.cost_usd
        calls[row.system] += row.calls
        if row.passages_asked:
            passages[row.system].append(row.passages_yielded)
            passages[f"{row.system}_asked"].append(row.passages_asked)
        for work in row.works:
            keys[row.system][row.query_id].add(work.key)
            per_system_works[row.system].append(work)
            works.setdefault((row.query_id, work.key), work)

    # The two composite baselines, built here rather than called separately: `B_oa` is
    # literally "the keyless stack plus OpenAlex", and asking OpenAlex twice to materialise
    # a union would have spent a call to compute a set operation.
    query_ids = sorted(language_of)
    for query_id in query_ids:
        keys["B_oa"][query_id] = keys["B"][query_id] | keys["OA"][query_id]
        keys["B_oa_or"][query_id] = keys["B"][query_id] | keys["OA_or"][query_id]

    # **Queries OpenAlex actually answered, and why this subset exists at all.** OpenAlex
    # returned HTTP 429 part-way through the run — "Insufficient budget. This request costs
    # $0.001 but you only have $0 remaining. Resets at midnight UTC" — and never recovered.
    # On a query it refused, `B_oa` collapses to `B`, so scoring a vendor's "unique beyond
    # B_oa" over that query would credit the vendor for finding something a baseline was
    # never asked about. Every OpenAlex-baseline figure is therefore computed over this
    # subset only, and the subset is reported beside the figure rather than buried.
    oa_answered = {row.query_id for row in rows if row.system == "OA" and not row.error} & {
        row.query_id for row in rows if row.system == "OA_or" and not row.error
    }

    relevant: dict[str, set[str]] = {}
    ungraded = 0
    for query_id in query_ids:
        pool = union([keys[s][query_id] for s in (*BASELINES, *CANDIDATES, "OA", "OA_or")])
        found = set()
        for key in pool:
            grade = grades.get((query_id, key))
            if grade is None or grade < 0:
                ungraded += 1
                continue
            if grade >= RELEVANT_AT:
                found.add(key)
        relevant[query_id] = found

    report: dict[str, Any] = {
        "item": (
            "EULEN_BACKEND_ARCHITECTURE.md §33.1 item 6 — the paper rung's disposition "
            "(§10.9), re-scoped by founder decision 2026-09-18 from 'Firecrawl vs. Elicit' "
            "to 'Exa and Firecrawl against Eulen's free academic stack'. Elicit is removed "
            "as a dependency and as a candidate; it is not a blocker here."
        ),
        "activity": "paper_retrieval_comparison (eulen/accounts/events/activity.py)",
        "at": now().date().isoformat(),
        "preregistration": "eval/papers/PREREGISTRATION.md",
        "raw_evidence": {
            "discoveries": recorded(RAW),
            "grades": recorded(GRADES),
            "rater": recorded(RATER),
        },
        "run": {
            "queries": header.get("_queries"),
            "results_per_system": LIMIT,
            "relevant_at": RELEVANT_AT,
            "bootstrap_resamples": BOOTSTRAP,
            "seed": SEED,
            "ungraded_pairs": ungraded,
            "urls_rekeyed_on_read": header.get("_rekeyed_on_read"),
            "rekey_note": (
                "key_from_url gained arXiv-URL and PubMed-URL handling after the discovery "
                "pass ran; url-shaped keys are re-derived from the stored locator on every "
                "read rather than by re-spending four vendors' quota. The count is printed "
                "because a silent change to the identity rule is a silent change to every "
                "recall figure built on it."
            ),
        },
    }

    report["judge_validation"] = judge_validation(grades)
    arabic_is_evidence = bool(report["judge_validation"].get("meets_floor"))

    report["discovery_volume"] = {
        system: {
            language: round(
                mean(float(len(keys[system][q])) for q in query_ids if language_of[q] == language),
                2,
            )
            for language in LANGUAGES
        }
        for system in (*BASELINES, *CANDIDATES, "OA", "OA_or", "B")
    }

    report["openalex_outage"] = {
        "what_happened": (
            "OpenAlex returned HTTP 429 from query en-31 onward and never recovered: "
            "'Insufficient budget. This request costs $0.001 but you only have $0 "
            "remaining. Resets at midnight UTC.' The keyless polite pool is metered like "
            "the keyed route, and its daily allowance was exhausted inside this one run."
        ),
        "queries_openalex_answered": sorted(oa_answered),
        "answered": len(oa_answered),
        "refused": len(query_ids) - len(oa_answered),
        "languages_answered": sorted({language_of[q] for q in oa_answered}),
        "consequence": (
            "Every B_oa / B_oa_or figure is computed over the answered subset only, and "
            "that subset is entirely English - so there is no OpenAlex-inclusive Arabic "
            "baseline in this run. The Arabic decision is read against B, and the "
            "separately-established fact that Eulen's own OpenAlex query shape returns "
            "zero on every Arabic question is reported under openalex_query_shape_defect."
        ),
        "finding_in_its_own_right": (
            "This bears on §33.1 item 9 (metered API vs. bulk snapshot). The free daily "
            "allowance was exhausted by roughly 80-90 searches from one address, which is "
            "far below what a single evaluation run needs, let alone production traffic."
        ),
    }
    report["primary"] = primary_metrics(keys, relevant, language_of, query_ids, oa_answered)
    report["decision_metrics"] = decision_metrics(
        keys, relevant, language_of, query_ids, oa_answered
    )
    report["precision_at_10"] = precision(keys, relevant, language_of, query_ids, oa_answered)
    report["passages"] = passage_metrics(passages, per_system_works, grades, language_of)
    report["metadata_completeness"] = metadata_metrics(per_system_works)
    report["latency_ms"] = {
        f"{system}|{language}": {
            "n": len(values),
            "p50": round(percentile(values, 0.50), 1),
            "p95": round(percentile(values, 0.95), 1),
            "mean": round(mean(values), 1),
        }
        for (system, language), values in sorted(latency.items())
    }
    report["reliability"] = {
        "errored_calls": dict(sorted(errors.items())),
        "vendor_calls": dict(sorted(calls.items())),
    }
    report["cost_measured_usd"] = {
        system: round(value, 4) for system, value in sorted(costs.items()) if value
    }
    report["accessibility"] = accessibility_block()
    report["openalex_query_shape_defect"] = OPENALEX_QUERY_SHAPE_DEFECT
    report["economics"] = economics(costs, len(query_ids))
    report["companion_runs"] = {
        "S6_exa_at_rung_5": "eval/launch/exa_websearch_arm.json",
        "exploratory_jordanian_domains": "eval/launch/exa_jordan_probe.json",
        "phase_1_what_exa_is": "eval/papers/exa-probes.json",
    }
    report["limitations"] = LIMITATIONS
    report["verdict"] = VERDICT
    report["arabic_numbers_are_evidence"] = arabic_is_evidence
    if not arabic_is_evidence:
        report["arabic_caveat"] = (
            "The Arabic grader did not clear the 0.70 agreement floor fixed in §3.1 of the "
            "pre-registration. Every Arabic relevance figure below is reported as "
            "uncalibrated and is not evidence for a decision. This is a finding, not a score."
        )

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))  # noqa: T201 — this is a CLI
    return 0


def scope(
    system: str,
    query_ids: Sequence[str],
    language: str,
    language_of: dict[str, str],
    oa_answered: set[str],
) -> list[str]:
    """The queries a given system's figure may honestly be averaged over.

    For an OpenAlex-inclusive baseline that is the subset OpenAlex answered; for everything
    else it is every query of that language. Two arms compared against each other are scoped
    by the narrower of the two, which `primary_metrics` does explicitly.
    """
    scoped = [q for q in query_ids if language_of[q] == language]
    if system in {"B_oa", "B_oa_or"}:
        return [q for q in scoped if q in oa_answered]
    return scoped


def primary_metrics(
    keys: dict[str, dict[str, set[str]]],
    relevant: dict[str, set[str]],
    language_of: dict[str, str],
    query_ids: Sequence[str],
    oa_answered: set[str],
) -> dict[str, Any]:
    """`pooled_relative_recall_at_10`, per system per language, with paired intervals.

    Queries whose pool holds no relevant work are excluded and counted, because the ratio is
    undefined there — scoring them as zero would punish whichever arm happened to be asked a
    question the literature does not answer, which is not a property of the arm.
    """
    rng = random.Random(SEED)
    per_query: dict[str, dict[str, float]] = defaultdict(dict)
    excluded: dict[str, int] = defaultdict(int)
    for query_id in query_ids:
        pool = relevant[query_id]
        if not pool:
            excluded[language_of[query_id]] += 1
            continue
        for system in (*BASELINES, *CANDIDATES):
            per_query[system][query_id] = len(keys[system][query_id] & pool) / len(pool)

    out: dict[str, Any] = {
        "_definition": (
            "per query, |relevant works the system returned| / |relevant works in the "
            "pooled union of every arm|, averaged within a language. Pooled relative "
            "recall overstates every system's absolute recall and favours a system that "
            "returns many distinct works; precision@10 is reported beside it because it "
            "moves the other way under that bias."
        ),
        "queries_excluded_no_relevant_work": dict(excluded),
        "by_system": {},
        "paired_differences": {},
    }
    for language in LANGUAGES:
        graded = [q for q in query_ids if language_of[q] == language and q in per_query["B"]]
        out["by_system"][language] = {}
        for system in (*BASELINES, *CANDIDATES):
            scoped = scope(system, graded, language, language_of, oa_answered)
            out["by_system"][language][system] = {
                "value": round(mean(per_query[system][q] for q in scoped), 4) if scoped else None,
                "queries": len(scoped),
            }
        for candidate in CANDIDATES:
            for baseline in BASELINES:
                # Scoped by the narrower arm, so a paired difference is always taken over
                # queries both arms were actually asked.
                both = [
                    q
                    for q in scope(baseline, graded, language, language_of, oa_answered)
                    if q in scope(candidate, graded, language, language_of, oa_answered)
                ]
                out["paired_differences"][f"{candidate}-{baseline}|{language}"] = _round(
                    paired(
                        [per_query[candidate][q] for q in both],
                        [per_query[baseline][q] for q in both],
                        rng,
                    )
                )
        out["paired_differences"][f"E-F|{language}"] = _round(
            paired([per_query["E"][q] for q in graded], [per_query["F"][q] for q in graded], rng)
        )
    return out


def decision_metrics(
    keys: dict[str, dict[str, set[str]]],
    relevant: dict[str, set[str]],
    language_of: dict[str, str],
    query_ids: Sequence[str],
    oa_answered: set[str],
) -> dict[str, Any]:
    """`unique_relevant_beyond_*` — the numbers that decide complement / fallback / unused."""
    rng = random.Random(SEED + 1)
    out: dict[str, Any] = {
        "_definition": (
            "unique_relevant_beyond_X[S] counts, per query, relevant works S returned that "
            "X did not, averaged within a language. Above zero with an interval excluding "
            "zero is 'complement' under §6 of the pre-registration."
        )
    }
    for language in LANGUAGES:
        everything = [q for q in query_ids if language_of[q] == language]
        block: dict[str, Any] = {}
        for candidate in CANDIDATES:
            other = "F" if candidate == "E" else "E"
            for label, against in (
                ("beyond_B", ("B",)),
                ("beyond_B_oa", ("B_oa",)),
                ("beyond_B_oa_or", ("B_oa_or",)),
                ("beyond_other_and_B_oa_or", ("B_oa_or", other)),
            ):
                scoped = (
                    [q for q in everything if q in oa_answered]
                    if any(name in {"B_oa", "B_oa_or"} for name in against)
                    else everything
                )
                counts = [
                    len(
                        keys[candidate][q]
                        & relevant[q] - union([keys[name][q] for name in against])
                    )
                    for q in scoped
                ]
                zeros = [0.0] * len(counts)
                block[f"{candidate}|{label}"] = {
                    "mean_per_query": round(mean(counts), 3),
                    "queries_with_at_least_one": sum(1 for c in counts if c),
                    "queries": len(counts),
                    "interval_vs_zero": _round(paired([float(c) for c in counts], zeros, rng)),
                }
        # McNemar on "did this arm contribute anything the baseline did not", which is the
        # binary the §10.9 wording actually turns on.
        for candidate in CANDIDATES:
            # Against `B` rather than `B_oa_or`, so this binary is defined on every query of
            # the language rather than only on the ones OpenAlex was still answering.
            contributed = [
                1 if keys[candidate][q] & relevant[q] - keys["B"][q] else 0 for q in everything
            ]
            block[f"{candidate}|mcnemar_contributed_beyond_B_vs_never"] = mcnemar(
                contributed, [0] * len(everything)
            )
        out[language] = block
    return out


def precision(
    keys: dict[str, dict[str, set[str]]],
    relevant: dict[str, set[str]],
    language_of: dict[str, str],
    query_ids: Sequence[str],
    oa_answered: set[str],
) -> dict[str, Any]:
    """Relevant share of what each arm returned — the counterweight to pooled recall.

    Pooled relative recall rewards an arm for returning many distinct works; precision@10
    penalises exactly that. Reported per language beside it for that reason, not as a
    tiebreak.

    Scoped like the recall figures: an OpenAlex-inclusive baseline is averaged only over the
    queries OpenAlex answered. Where it answered none, the arm is omitted rather than
    printed as a silent copy of `B`.
    """
    out: dict[str, Any] = {
        "_note": (
            "Scoped the same way as the recall figures. B_oa and B_oa_or appear only for a "
            "language where OpenAlex answered; in Arabic it answered nothing, so they are "
            "absent rather than shown as an unlabelled duplicate of B."
        )
    }
    for language in LANGUAGES:
        block: dict[str, float] = {}
        for system in (*BASELINES, *CANDIDATES, "OA", "OA_or"):
            scoped = scope(system, query_ids, language, language_of, oa_answered)
            if system in {"B_oa", "B_oa_or", "OA", "OA_or"}:
                scoped = [q for q in scoped if q in oa_answered]
            answered = [q for q in scoped if keys[system][q]]
            if not answered:
                continue
            block[system] = round(
                mean(len(keys[system][q] & relevant[q]) / len(keys[system][q]) for q in answered),
                4,
            )
        out[language] = block
    return out


def passage_metrics(
    passages: dict[str, list[int]],
    per_system_works: dict[str, list[Any]],
    grades: dict[tuple[str, str], int],
    language_of: dict[str, str],
) -> dict[str, Any]:
    """`S1` — whether either vendor actually delivers passage-shaped text, and how often.

    Reported as an availability rate first, because that is where the surprise was: §10.9
    adopted `read_paper` for "the passages inside a paper that answer a specific question",
    and a passage that is not returned cannot be useful however good it would have been.
    """
    out: dict[str, Any] = {
        "_definition": (
            "yield = papers for which the vendor returned at least one passage-shaped "
            "excerpt, over papers asked. Firecrawl is asked for the production "
            "MAX_PAPERS_READ=4 per query; Exa returns highlights for all ten results in the "
            "same billed request."
        )
    }
    for system in CANDIDATES:
        asked = sum(passages.get(f"{system}_asked", ()))
        yielded = sum(passages.get(system, ()))
        out[system] = {
            "papers_asked": asked,
            "papers_yielding_a_passage": yielded,
            "yield_rate": round(yielded / asked, 4) if asked else None,
        }
        texts = [w for w in per_system_works[system] if w.passage.strip()]
        out[system]["mean_passage_chars"] = (
            round(mean(float(len(w.passage)) for w in texts), 1) if texts else None
        )
        abstracts = [w for w in per_system_works[system] if w.abstract.strip()]
        out[system]["works_with_abstract"] = len(abstracts)
        out[system]["works_total"] = len(per_system_works[system])
    return out


def metadata_metrics(per_system_works: dict[str, list[Any]]) -> dict[str, Any]:
    """`S2` — what §10.7's credibility join and §10.12's citation enforcer would actually get.

    **Two of these fields measure Eulen's abstraction rather than the vendor's API, and the
    report says which.** The baseline arms reach their providers through
    `ExternalCandidate`, whose credibility object carries `doi`, `external_ids`, `in_doaj`,
    `retracted`, `citation_count` and `year` — and no author list and no venue. So a zero
    under `authors` for a baseline arm means *Eulen does not carry it*, not that DOAJ or
    Crossref failed to send it. Reporting that as a vendor deficiency would be inventing a
    finding, so it is reported as what it is.

    **`doi` is derived from the canonical key as well as the `doi` field**, because the key
    is what the credibility join would actually look up (`CredibilitySignals.key` prefers a
    DOI and falls back to the first external id). An earlier version of this function read
    only the `doi` field, which the baseline providers leave empty even when the work's
    identity *is* a DOI — and so reported the free stack as carrying no DOIs at all, which
    is false: 1,372 of its 1,720 works are DOI-keyed.
    """
    abstraction_limited = {"B", "B_oa", "B_oa_or", "OA", "OA_or"}
    out: dict[str, Any] = {
        "_definition": (
            "Share of returned works carrying each field. A DOI is what "
            "CredibilitySignals keys on and what the Retraction Watch and citation-count "
            "joins need; an abstract is what §10.12 verifies a quotation against; a "
            "locator is what a student clicks."
        ),
        "_doi_is_derived_from": (
            "the canonical key when it is a DOI, or the provider's own doi field — i.e. "
            "what §10.7's credibility join could key on, not which field it arrived in."
        ),
        "_authors_and_venue_caveat": (
            "For the baseline and OpenAlex arms these are properties of Eulen's "
            "ExternalCandidate/CredibilitySignals shape, which carries neither, rather "
            "than of the provider's API. Marked `not_carried_by_eulen` rather than scored "
            "as a zero, because a harness gap reported as a vendor deficiency is a "
            "manufactured finding."
        ),
        "_firecrawl_zeroes_are_scoped_to_the_discovery_call": (
            "F's authors and year are 0.0 for the *discovery* response: a "
            "`search_papers` result carries only abstract, ids, paperId, primaryId, score "
            "and title. `read_paper`'s `paper` object does add authors and createdDate, so "
            "the metadata is reachable — at the price of a second call per paper, and only "
            "for the MAX_PAPERS_READ=4 the rung reads. F's 0.0 locator_url is not scoped: "
            "**the research index returns no URL on either call**, so a citation's link has "
            "to be resolved by Eulen from the identifier."
        ),
        "_exa_venue_is_a_real_zero": (
            "Exa's publication entity schema has no venue field at all, which is one of "
            "the three things its own documentation says the publication category returns "
            "('authors, venue, and citations'). See eval/papers/exa-probes.json."
        ),
    }
    for system, collected in sorted(per_system_works.items()):
        if not collected:
            continue
        total = len(collected)
        limited = system in abstraction_limited
        out[system] = {
            "works": total,
            "doi": round(sum(1 for w in collected if w.doi or w.key.startswith("doi:")) / total, 4),
            "any_canonical_identifier": round(
                sum(1 for w in collected if w.key and not w.key.startswith("url:")) / total, 4
            ),
            "abstract": round(sum(1 for w in collected if w.abstract.strip()) / total, 4),
            "authors": (
                "not_carried_by_eulen"
                if limited
                else round(sum(1 for w in collected if w.authors) / total, 4)
            ),
            "year": round(sum(1 for w in collected if w.year) / total, 4),
            "venue": (
                "not_carried_by_eulen"
                if limited
                else round(sum(1 for w in collected if w.venue) / total, 4)
            ),
            "locator_url": round(sum(1 for w in collected if w.url) / total, 4),
            "gradable_text": round(sum(1 for w in collected if grading_text(w)[0]) / total, 4),
        }
    return out


def judge_validation(grades: dict[tuple[str, str], int]) -> dict[str, Any]:
    """§3.1 — the Arabic grader against an independent rater, or a refusal to claim one.

    The rater file is written **before** this runs and never sees the grader's scores; if it
    does not exist, this reports that the validation has not been done rather than reporting
    a rate it could not have measured.
    """
    if not RATER.exists():
        return {
            "status": "not_performed",
            "meets_floor": False,
            "detail": (
                "eval/papers/rater-v1.json does not exist. §3.1 of the pre-registration "
                "requires an independent Arabic rating before any Arabic relevance number "
                "is treated as evidence."
            ),
        }
    payload = json.loads(RATER.read_text(encoding="utf-8"))
    pairs = payload["ratings"]
    compared = []
    for row in pairs:
        judged = grades.get((row["query_id"], row["key"]))
        if judged is None or judged < 0:
            continue
        compared.append((judged, int(row["grade"])))
    if not compared:
        return {"status": "no_overlap", "meets_floor": False, "n": 0}
    binary = [1 if (a >= RELEVANT_AT) == (b >= RELEVANT_AT) else 0 for a, b in compared]
    exact = [1 if a == b else 0 for a, b in compared]
    judge_higher = sum(1 for a, b in compared if a > b)
    rater_higher = sum(1 for a, b in compared if a < b)
    agreement = statistics.fmean(binary)
    return {
        "status": "performed",
        "n": len(compared),
        "sample": payload.get("sample"),
        "binary_agreement": round(agreement, 4),
        "exact_band_agreement": round(statistics.fmean(exact), 4),
        "floor": MINIMUM_AGREEMENT,
        "meets_floor": agreement >= MINIMUM_AGREEMENT,
        "direction": {"judge_graded_higher": judge_higher, "rater_graded_higher": rater_higher},
        "_note": (
            "Agreement is on the binary relevant/not-relevant decision the metrics use, "
            "because that is the judgment at risk. Exact-band agreement on the 0-3 scale is "
            "reported beside it, and the direction of the disagreements is reported because "
            "a one-directional residual would mean the grader is biased rather than noisy."
        ),
    }


def _round(block: dict[str, float]) -> dict[str, float]:
    """Round a `paired` block for the report. `n` is an int and is left alone."""
    return {key: (value if key == "n" else round(value, 4)) for key, value in block.items()}


if __name__ == "__main__":
    raise SystemExit(build())
