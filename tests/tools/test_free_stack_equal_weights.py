"""The equal-weight topology finding, recomputed from the committed free-stack campaign.

`eval/papers/free-stack-ndcg-contribution.md` records what each English provider is worth under
the fusion weights `3ec6e3e` shipped — every weight `1.0` — and that classification is the
attribution behind a plan decision now made: PubMed's participation measured net-negative and
`plans.py` no longer consults it, re-derived with the tie envelope in
`eval/launch/free_stack_production.json`.

This test is what keeps the attribution a *measured* claim rather than a remembered one: it
recomputes the leave-one-provider-out classification from the committed per-provider lists and
the committed grades through the tool's own `analyse`, so the campaign, the weights or the
metric moving fails here rather than silently invalidating the record.
"""

from __future__ import annotations

from typing import Any

import pytest

from tools import free_stack_contribution


@pytest.fixture(scope="module")
def recomputed() -> dict[str, Any]:
    """The tool's own analysis over the committed campaign, computed once for both assertions."""
    return free_stack_contribution.analyse(
        free_stack_contribution.RAW, free_stack_contribution.GRADES
    )


def test_pubmed_is_net_negative_and_crossref_is_essential_in_english(
    recomputed: dict[str, Any],
) -> None:
    classification = recomputed["classification"]["en"]
    assert classification["pubmed"]["class"] == "net-negative"
    assert classification["crossref"]["class"] == "essential"
    assert classification["openalex"]["class"] == "essential"

    pubmed = recomputed["contribution"]["en"]["pubmed"]["leave_one_out"]["ndcg_at_10_fixed"]
    assert pubmed["difference"] == pytest.approx(0.0861, abs=0.002), pubmed
    assert pubmed["low"] > 0.0, pubmed

    crossref = recomputed["contribution"]["en"]["crossref"]["leave_one_out"]["ndcg_at_10_fixed"]
    assert crossref["difference"] == pytest.approx(-0.1252, abs=0.002), crossref
    assert crossref["high"] < 0.0, crossref


def test_the_arabic_classification_is_unchanged(recomputed: dict[str, Any]) -> None:
    """The finding is an English one. The Arabic plan consults OpenAlex and DOAJ and nothing
    else, and the equal weights changed neither its surface set nor either classification."""
    classification = recomputed["classification"]["ar"]

    assert classification["openalex"]["class"] == "essential"
    assert classification["doaj"]["class"] == "conditional"
