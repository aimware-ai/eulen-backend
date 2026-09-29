"""§33.1 item 8: tuning §10.7.1's Arabic re-verification threshold against the gold set.

```
uv run python -m tools.language_threshold --out eval/launch/language_threshold.json
```

**§33.1 item 8 is a standing instruction, which is why this is a command rather than a
number somebody once chose:** *"tune the detector's accept threshold against the gold set
until Arabic false positives from OpenAlex and DOAJ are suppressed without dropping genuine
Arabic results."* Both halves of that sentence are measurable and both are measured here.

**The labelled corpus is the gold set, because it is the one §33.1 names.** It loads whichever
version is current (`eval/gold/v2/corpus.jsonl`): 215 real open-access documents with a
per-document language label and the abstract text each was retrieved with — 108 English and
107 Arabic. An Arabic document that the detector rejects is a false negative; an English
document it accepts *as Arabic* is exactly the false positive §10.7.1 documents OpenAlex and
DOAJ producing.

**And the wild is sampled too, because the gold set is clean by construction.** Its Arabic
half was already verified when the set was built, so a sweep over it alone would measure a
detector against material selected to pass. `--doaj` additionally pulls live records from
DOAJ's Arabic-designated journals — the precise upstream signal §10.7.1 calls a proxy — and
reports what share of them are not Arabic at all. That is the population the threshold has
to survive.

**Script, not language.** The detector measures the share of *letters* that are Arabic
script (`language.script_ratio`), which is what §10.3.3 specifies and what actually
separates the documented failure — English text flagged Arabic. It does not separate Arabic
from Persian or Urdu, which share the script, and the gold set's own history is the proof:
`ar-065` was a Persian abstract that passed at 0.679 and was carried as Arabic until C2
removed it. §10.7.1 accepts that limit for the *product*, whose failure mode is English text
flagged Arabic; the evaluation set cannot lean on the check alone, which is why pairs are
added by curation.

**A separating threshold is reported as an interval, not a point.** Where the two classes
are cleanly separable there is a *range* of thresholds with no error, and the honest output
is that range plus the midpoint — a value chosen at the very edge of it would be one noisy
record away from failing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx2

from config import Environment, load_settings
from eulen.knowledge.evaluation import gold as gold_set
from eulen.knowledge.external import language as language_check

REPOSITORY_ROOT: Final = Path(__file__).resolve().parent.parent

EXIT_OK: Final = 0
EXIT_NO_SEPARATION: Final = 1
EXIT_UNRUNNABLE: Final = 2
"""Three outcomes. A corpus the detector cannot separate at any threshold is a finding
about the detector, not a failed run, and it must not read the same as a missing gold set.
"""

STEPS: Final = 101
"""Thresholds sampled across `[0, 1]` — every hundredth, which is finer than the setting
is ever written to."""

DOAJ_SEARCH: Final = "https://doaj.org/api/search/articles/"
DOAJ_ARABIC_JOURNALS: Final = "bibjson.journal.language:AR"
"""DOAJ records the journal's declared languages as ISO codes, not names.

The distinction matters: `bibjson.journal.language:Arabic` is accepted by the API and
returns *zero* results, so a query written that way looks like "no Arabic journals"
rather than like a mistake.
"""


@dataclass(frozen=True, slots=True)
class Record:
    """One labelled document, reduced to what the detector actually reads."""

    identifier: str
    language: str
    text: str

    @property
    def ratio(self) -> float:
        return language_check.script_ratio(self.text)


def corpus_records(directory: Path) -> tuple[Record, ...]:
    """The gold set's documents as title-plus-abstract, the pair §10.7.1 checks.

    The first chunk is the abstract the document was retrieved with, which is what an
    academic candidate carries; taking the whole document would measure a body of text no
    upstream record ever supplies.
    """
    gold = gold_set.load(directory)
    return tuple(
        Record(
            identifier=document.id,
            language=document.language,
            text=f"{document.title} {document.chunks[0].text}"
            if document.chunks
            else document.title,
        )
        for document in gold.documents
    )


@dataclass(frozen=True, slots=True)
class Outcome:
    """What one threshold does to the labelled corpus."""

    threshold: float
    false_positives: int
    false_negatives: int

    @property
    def errors(self) -> int:
        return self.false_positives + self.false_negatives

    def as_json(self) -> dict[str, Any]:
        return {
            "threshold": round(self.threshold, 2),
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "errors": self.errors,
        }


def sweep(records: tuple[Record, ...]) -> tuple[Outcome, ...]:
    """Every threshold's error count over the labelled corpus.

    A *false positive* is a non-Arabic record the detector would admit into an Arabic
    result set; a *false negative* is a genuine Arabic record it would drop. §33.1 item 8
    asks for the first to be suppressed without the second appearing, so both are counted
    separately rather than folded into one accuracy figure that could hide either.
    """
    arabic = [r.ratio for r in records if r.language == gold_set.ARABIC]
    other = [r.ratio for r in records if r.language != gold_set.ARABIC]
    return tuple(
        Outcome(
            threshold=index / (STEPS - 1),
            false_positives=sum(1 for ratio in other if ratio >= index / (STEPS - 1)),
            false_negatives=sum(1 for ratio in arabic if ratio < index / (STEPS - 1)),
        )
        for index in range(STEPS)
    )


def clean_interval(outcomes: tuple[Outcome, ...]) -> tuple[float, float] | None:
    """The contiguous range of thresholds that makes no error at all, if one exists."""
    perfect = [outcome.threshold for outcome in outcomes if outcome.errors == 0]
    return (min(perfect), max(perfect)) if perfect else None


async def doaj_sample(client: httpx2.AsyncClient, *, pages: int, page_size: int) -> dict[str, Any]:
    """Live records from DOAJ's Arabic-designated journals, and what share are Arabic.

    §10.7.1 records DOAJ's article-level language as *the journal's* declared language — a
    proxy — and the gold set cannot show that, because its Arabic half was verified when it
    was built. This measures the raw upstream signal the threshold exists to filter.
    """
    ratios: list[float] = []
    for page in range(1, pages + 1):
        response = await client.get(
            f"{DOAJ_SEARCH}{DOAJ_ARABIC_JOURNALS}",
            params={"pageSize": page_size, "page": page},
            timeout=60.0,
        )
        response.raise_for_status()
        for result in response.json().get("results", []):
            bibjson = result.get("bibjson", {})
            title = bibjson.get("title") or ""
            abstract = bibjson.get("abstract") or ""
            text = f"{title} {abstract}".strip()
            if text:
                ratios.append(language_check.script_ratio(text))
    return {"sampled": len(ratios), "ratios": ratios}


def _report(
    records: tuple[Record, ...],
    outcomes: tuple[Outcome, ...],
    interval: tuple[float, float] | None,
    configured: float,
    doaj: dict[str, Any] | None,
) -> dict[str, Any]:
    arabic = [r.ratio for r in records if r.language == gold_set.ARABIC]
    other = [r.ratio for r in records if r.language != gold_set.ARABIC]
    at_configured = next(o for o in outcomes if abs(o.threshold - configured) < 1e-9)
    payload: dict[str, Any] = {
        "item": "§33.1 item 8 — Arabic language-verification threshold",
        "corpus": {
            "documents": len(records),
            "arabic": len(arabic),
            "other": len(other),
            "arabic_ratio_min": round(min(arabic), 4) if arabic else None,
            "arabic_ratio_median": round(statistics.median(arabic), 4) if arabic else None,
            "other_ratio_max": round(max(other), 4) if other else None,
            "other_ratio_median": round(statistics.median(other), 4) if other else None,
        },
        "configured_threshold": configured,
        "at_configured_threshold": at_configured.as_json(),
        "clean_interval": None
        if interval is None
        else {"low": round(interval[0], 2), "high": round(interval[1], 2)},
        # Not the interval's midpoint. The two error kinds are not symmetric here: with no
        # non-Arabic record scoring above zero there is no false-positive pressure at all,
        # while a genuine Arabic abstract carrying a long English co-title sits well below
        # its class median. The margin that matters is the one below the threshold, so the
        # figures are reported and the choice is left where its reasoning already lives —
        # `ARABIC_VERIFICATION_RATIO`'s own docstring.
        "margin_below_configured": round(min(arabic) - configured, 4) if arabic else None,
        "margin_above_configured": round(configured - max(other), 4) if other else None,
        "sweep": [outcome.as_json() for outcome in outcomes],
    }
    if doaj is not None and doaj["sampled"]:
        ratios = doaj["ratios"]
        payload["doaj_live_sample"] = {
            "what": (
                "Records from DOAJ's Arabic-designated journals — the upstream signal "
                "§10.7.1 calls a proxy for the article's own language."
            ),
            "sampled": doaj["sampled"],
            "median_ratio": round(statistics.median(ratios), 4),
            "not_arabic_at_configured_threshold": sum(1 for r in ratios if r < configured),
            "share_not_arabic": round(sum(1 for r in ratios if r < configured) / len(ratios), 4),
        }
    return payload


async def run(directory: Path, *, doaj_pages: int, page_size: int) -> tuple[int, dict[str, Any]]:
    records = corpus_records(directory)
    if not records:
        return EXIT_UNRUNNABLE, {"error": f"No gold documents in {directory}."}

    outcomes = sweep(records)
    interval = clean_interval(outcomes)
    configured = load_settings(Environment.LOCAL).arabic_verification_ratio

    doaj: dict[str, Any] | None = None
    if doaj_pages:
        async with httpx2.AsyncClient() as client:
            doaj = await doaj_sample(client, pages=doaj_pages, page_size=page_size)

    payload = _report(records, outcomes, interval, configured, doaj)
    return (EXIT_OK if interval is not None else EXIT_NO_SEPARATION), payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="language_threshold", description="§33.1 item 8's threshold sweep."
    )
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--doaj-pages",
        type=int,
        default=3,
        help="Pages of live DOAJ records to sample. 0 skips the network entirely.",
    )
    parser.add_argument("--page-size", type=int, default=50)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    directory = arguments.gold or gold_set.default_directory(REPOSITORY_ROOT)
    status, payload = asyncio.run(
        run(directory, doaj_pages=arguments.doaj_pages, page_size=arguments.page_size)
    )
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if arguments.out is not None:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)  # noqa: T201 — this is a CLI
    return status


if __name__ == "__main__":
    sys.exit(main())
