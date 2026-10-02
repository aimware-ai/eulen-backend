"""The CORE / Semantic Scholar evaluation's committed outputs are what its committed evidence gives.

The decision names a retrieval topology and the provider set that stays parked, so each output is
held to a byte-for-byte reproduction from the recorded lists, grades and ranked pages, and the
pre-registration the choice was made under is held to the file the shortlist froze against.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import free_stack_blindspots as blindspots
from tools import free_stack_data as data
from tools import free_stack_enrichment as enrichment
from tools import free_stack_explore as explore
from tools import free_stack_topology as topology
from tools import free_stack_v2 as campaign
from tools.paths import fingerprint

CONFIRM = data.Split.CONFIRM


def committed(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_the_shortlist_and_the_decision_name_the_preregistration_that_is_committed() -> None:
    """The pre-registration is frozen: the rule in it is the rule that chose, so the file the
    shortlist and the decision recorded is the file in the repository."""
    shortlist = json.loads(explore.shortlist_path().read_text(encoding="utf-8"))
    decision = json.loads(
        (topology.OUTPUT_DIRECTORY / "decision-confirm.json").read_text(encoding="utf-8")
    )
    current = fingerprint(explore.PREREGISTRATION)

    assert shortlist["preregistration"] == current
    assert decision["preregistration"] == current


@pytest.mark.parametrize("split_", [data.Split.HELD_OUT, CONFIRM], ids=lambda s: s.value)
def test_the_committed_blind_spot_analysis_is_what_the_committed_evidence_gives(
    split_: data.Split,
) -> None:
    document = blindspots.analyse(split_, now_year=campaign.discovery_year(split_))

    regenerated = json.dumps(document, indent=2, ensure_ascii=False) + "\n"

    assert regenerated == committed(blindspots.output_path(split_))


def test_the_committed_shortlist_is_what_the_exploration_gives() -> None:
    """The frozen shortlist is reproducible from the exploration set's reranked scores; only the
    pre-registration's fingerprint is compared separately (above)."""
    regenerated = explore.build_shortlist(data.Split.HELD_OUT)
    recorded = json.loads(explore.shortlist_path().read_text(encoding="utf-8"))

    assert regenerated == recorded


@pytest.mark.timeout(1500)
def test_the_committed_topology_decision_is_what_the_committed_evidence_gives() -> None:
    """Includes the operations scorecard, the cross-validation, the gates-waived analysis and the
    rerank-depth experiment — every figure the decision's report quotes."""
    regenerated = json.dumps(topology.build(CONFIRM), indent=2, ensure_ascii=False) + "\n"

    assert regenerated == committed(topology.OUTPUT_DIRECTORY / "decision-confirm.json")


def test_the_enrichment_analysis_names_the_documents_it_was_made_under() -> None:
    """The pre-registration is frozen and the deviations append-only: the output records the
    fingerprint of each, so a deviation entered after the analysis means it is run again."""
    document = json.loads(enrichment.output_path(CONFIRM).read_text(encoding="utf-8"))

    assert document["preregistration"] == fingerprint(enrichment.PREREGISTRATION)
    assert document["deviations"] == fingerprint(enrichment.DEVIATIONS)


@pytest.mark.timeout(1500)
def test_the_committed_enrichment_analysis_is_what_the_committed_evidence_gives() -> None:
    """The prefix check, the arrival states' scores, the grace curve and the depth curves — every
    figure the report quotes — from the recorded lists, timings, rankings and grades."""
    regenerated = json.dumps(enrichment.build(CONFIRM), indent=2, ensure_ascii=False) + "\n"

    assert regenerated == committed(enrichment.output_path(CONFIRM))
