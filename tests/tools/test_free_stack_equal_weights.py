"""The equal-weight topology finding, recomputed from the committed free-stack campaign.

`eval/papers/free-stack-ndcg-contribution.md` records what each English provider is worth under
the fusion weights `3ec6e3e` shipped — every weight `1.0`. That record is what
`EULEN_BACKEND_IMPLEMENTATION_PLAN.md` §14 carries as an open routing question, and it says
PubMed is **net-negative** (removing it raises English nDCG@10 by +0.0861 [+0.0562, +0.1183])
while Crossref is **essential** (−0.1252 [−0.1734, −0.0811]).

This test is what keeps that a *measured* claim rather than a remembered one: it recomputes the
leave-one-provider-out classification from the committed per-provider lists and the committed
grades through the tool's own `analyse`, so the plan's weights, the campaign or the metric moving
fails here rather than silently invalidating the record. The classification is a function of the
weights, which is why the report reports it rather than acting on it — if the English plan's
participation changes, this test is where that decision has to be acknowledged.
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
