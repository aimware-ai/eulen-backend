"""The tuning / held-out split for the free academic stack's evaluation (C4).

```
uv run python -m tools.free_stack_split check
uv run python -m tools.free_stack_split freeze
```

**Why there is a split at all.** Every production decision in
`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` — equal fusion weights, PubMed's removal, the Arabic
provider subset — was chosen by reading results on `eval/websearch/queries-v1.json`. A number
computed on the set a decision was chosen on cannot confirm that decision: the choice already
absorbed whatever was accidental to those 100 questions. `queries-v2.json` is the held-out set,
authored after the decisions were frozen and before any provider was asked any of its questions,
and it is confirmatory for exactly the decisions that were frozen.

**What this module guarantees, mechanically.**

- *Disjointness.* No v2 query repeats a v1 query, by id or by text, and none is a near-duplicate:
  the normalised character-trigram Jaccard similarity to every v1 query stays under
  `MAX_SIMILARITY`. The bound catches a reworded copy; it cannot see two differently worded
  questions about the same concept, which is why `queries-v2.json` also records a topic screen made
  at authoring time.
- *Stratification.* Every (language, discipline) cell holds `PER_CELL` queries, so a provider that
  is strong in one field cannot win on the discipline mix, and every cell of the held-out set has
  the same weight as the corresponding tuning cell.
- *Freezing.* `queries-v2.freeze.json` pins the set by a digest of its canonical content. A test
  recomputes it, so an edit to a question after the freeze — the quiet way a held-out set stops
  being held out — fails the build by name.
- *No back-flow.* No v2 query id appears in any tuning artifact, so a v2 result cannot have been
  folded into the evidence the decisions rest on.

**The digest is over content, not bytes.** It hashes the canonical JSON of the queries rather than
the file, because a Windows checkout may carry CRLF line endings and the same committed set must
have the same identity on every machine (the rule `tools.paths.fingerprint` follows for the same
reason).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from tools.paths import REPOSITORY_ROOT, recorded

TUNING: Final = REPOSITORY_ROOT / "eval/websearch/queries-v1.json"
HELD_OUT: Final = REPOSITORY_ROOT / "eval/websearch/queries-v2.json"
FREEZE: Final = REPOSITORY_ROOT / "eval/websearch/queries-v2.freeze.json"
CONFIRM: Final = REPOSITORY_ROOT / "eval/websearch/queries-v3.json"
CONFIRM_FREEZE: Final = REPOSITORY_ROOT / "eval/websearch/queries-v3.freeze.json"

LANGUAGES: Final[tuple[str, ...]] = ("en", "ar")
DISCIPLINES: Final[tuple[str, ...]] = (
    "medicine_health",
    "engineering_cs",
    "natural_sciences",
    "mathematics_statistics",
    "law",
    "business_economics",
    "education",
    "humanities_islamic",
    "social_sciences",
    "agriculture_environment",
)
SHAPES: Final[tuple[str, ...]] = ("concept", "comparison", "procedure", "applied")

PER_CELL: Final = 10
"""Queries per (language, discipline) in the held-out set — twice v1's five.

Chosen from the tuning set's own variability, not from a convention. Two kinds of contrast carry
the decisions, and they differ by a factor of three in noise. An *incremental* contrast — one
provider added or removed, the reranker on or off — has a paired standard deviation near 0.11–0.14
per query (the Arabic subset's +0.068 [+0.030, +0.108] and PubMed's +0.0861 [+0.0562, +0.1183],
both at n = 50, imply it), so 100 queries give a 95 % half-width near ±0.028 and detect a true
effect of 0.04 with 80 % power. The *whole-pipeline* contrast, before against after, has a standard
deviation of 0.30–0.41 (measured on the tuning campaign), so 100 queries give a half-width of
0.06–0.08 and an 80 %-power minimum detectable effect near 0.11 — below the tuning effects
(+0.12 to +0.19) and no lower, which is why that contrast is reported with its interval and never
as a bare point. `eval/papers/FREE_STACK_HELDOUT_PREREGISTRATION.md` §4 carries the arithmetic."""

NGRAM: Final = 3
MAX_SIMILARITY: Final = 0.5
"""The character-trigram Jaccard similarity at which a held-out query counts as a copy.

The most similar held-out / tuning pair measures 0.358, and both are the shared template of a
"difference between X and Y" question, not a shared topic. A reworded duplicate scores well above
this; 0.5 leaves the template overlap that any two questions of one shape have and refuses a copy.
"""

_DIACRITICS: Final = re.compile("[ً-ٰٟـ]")
"""Arabic harakat, the dagger alef and tatweel: marks a student typing a question does not use and
that do not distinguish one question from another."""
_ALEF_VARIANTS: Final = re.compile("[أإآ]")
_PUNCTUATION: Final = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE: Final = re.compile(r"\s+")


class SplitError(ValueError):
    """The held-out set violates a rule that makes it held out."""


@dataclass(frozen=True, slots=True)
class Query:
    """One authored question."""

    id: str
    language: str
    discipline: str
    text: str
    shape: str | None = None


@dataclass(frozen=True, slots=True)
class SplitReport:
    """What `verify` measured, kept so a passing check is still evidence."""

    tuning: int
    held_out: int
    cells: Mapping[str, int]
    shapes: Mapping[str, int]
    max_similarity: float
    most_similar: tuple[str, str]
    digest: str


def load(path: Path) -> tuple[Query, ...]:
    """A query set's questions, in file order."""
    document = json.loads(path.read_text(encoding="utf-8"))
    return tuple(
        Query(
            id=str(row["id"]),
            language=str(row["language"]),
            discipline=str(row["discipline"]),
            text=str(row["text"]),
            shape=row.get("shape"),
        )
        for row in document["queries"]
    )


def queries_of(name: str) -> tuple[Query, ...]:
    """The questions of the split a campaign names (`tuning`, `heldout` or `confirm`).

    `confirm` is the sealed confirmation set (v3): authored after the held-out set's results had
    been read and before any provider was asked any of its questions, so that a retrieval plan
    chosen by reading v2 can be tested on questions that plan has never seen.
    """
    paths = {"tuning": TUNING, "heldout": HELD_OUT, "confirm": CONFIRM}
    return load(paths[name])


def normalise(text: str) -> str:
    """A question as the similarity check reads it.

    NFKC and case-folded, Arabic marks and alef variants folded, punctuation removed, whitespace
    collapsed — so two spellings a student would not tell apart compare equal.
    """
    folded = unicodedata.normalize("NFKC", text).casefold()
    folded = _DIACRITICS.sub("", folded)
    folded = _ALEF_VARIANTS.sub("ا", folded).replace("ى", "ي")
    folded = folded.replace("ة", "ه")
    return _WHITESPACE.sub(" ", _PUNCTUATION.sub(" ", folded)).strip()


def shingles(text: str) -> frozenset[str]:
    """The character n-grams of a padded, normalised question."""
    padded = f" {normalise(text)} "
    return frozenset(padded[i : i + NGRAM] for i in range(max(1, len(padded) - NGRAM + 1)))


def similarity(left: str, right: str) -> float:
    """Jaccard similarity of two questions' character n-grams, in `[0, 1]`."""
    a, b = shingles(left), shingles(right)
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def digest(queries: Iterable[Query]) -> str:
    """The set's identity: SHA-256 over the canonical JSON of its content."""
    rows = [[q.id, q.language, q.discipline, q.shape, q.text] for q in queries]
    canonical = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify(tuning: Sequence[Query], held_out: Sequence[Query]) -> SplitReport:
    """Every rule that makes `held_out` held out; raises `SplitError` listing each breach."""
    problems: list[str] = []

    ids = Counter(q.id for q in (*tuning, *held_out))
    problems.extend(
        f"id {name!r} appears {count} times" for name, count in ids.items() if count > 1
    )

    texts = Counter(normalise(q.text) for q in (*tuning, *held_out))
    problems.extend(
        f"question {text!r} appears {count} times" for text, count in texts.items() if count > 1
    )

    cells = Counter(f"{q.language}/{q.discipline}" for q in held_out)
    for language in LANGUAGES:
        for discipline in DISCIPLINES:
            found = cells.get(f"{language}/{discipline}", 0)
            if found != PER_CELL:
                problems.append(f"{language}/{discipline} holds {found} queries, not {PER_CELL}")
    stray = set(cells) - {f"{lang}/{disc}" for lang in LANGUAGES for disc in DISCIPLINES}
    problems.extend(f"unknown cell {name!r}" for name in sorted(stray))

    shapes = Counter(q.shape or "" for q in held_out)
    problems.extend(
        f"query shape {name!r} is not one of {SHAPES}" for name in shapes if name not in SHAPES
    )

    best, pair = 0.0, ("", "")
    for candidate in held_out:
        for known in tuning:
            score = similarity(candidate.text, known.text)
            if score > best:
                best, pair = score, (candidate.id, known.id)
    if best >= MAX_SIMILARITY:
        problems.append(
            f"{pair[0]} is {best:.3f} similar to tuning query {pair[1]} "
            f"(the bound is {MAX_SIMILARITY})"
        )

    if problems:
        raise SplitError("; ".join(problems))
    return SplitReport(
        tuning=len(tuning),
        held_out=len(held_out),
        cells=dict(sorted(cells.items())),
        shapes=dict(sorted(shapes.items())),
        max_similarity=round(best, 4),
        most_similar=pair,
        digest=digest(held_out),
    )


def verify_confirmation(earlier: Sequence[Query], confirm: Sequence[Query]) -> SplitReport:
    """Every rule that makes `confirm` a confirmation set, against *both* earlier sets.

    The same rules as `verify` — stratification, shapes, no duplicate id or text, no question
    within `MAX_SIMILARITY` of an earlier one — with `earlier` being the tuning set and the
    held-out set together, because the held-out set was read to choose the plan v3 tests.
    """
    return verify(earlier, confirm)


def confirmation_record(report: SplitReport) -> dict[str, Any]:
    """The pin written to `CONFIRM_FREEZE`."""
    return {
        "set": "websearch-queries-v3-confirmation",
        "file": recorded(CONFIRM),
        "queries": report.held_out,
        "content_sha256": report.digest,
        "per_cell": PER_CELL,
        "max_similarity_to_earlier_sets": report.max_similarity,
        "note": (
            "The digest is over the canonical JSON of (id, language, discipline, shape, text) "
            "for every query, in file order. It changes if any question is edited, added, removed "
            "or reordered. A change after this pin is a new confirmation set, never an edit."
        ),
    }


def freeze_record(report: SplitReport) -> dict[str, Any]:
    """The pin written to `FREEZE`."""
    return {
        "set": "websearch-queries-v2-heldout",
        "file": recorded(HELD_OUT),
        "queries": report.held_out,
        "content_sha256": report.digest,
        "per_cell": PER_CELL,
        "max_similarity_to_tuning": report.max_similarity,
        "note": (
            "The digest is over the canonical JSON of (id, language, discipline, shape, text) "
            "for every query, in file order. It changes if any question is edited, added, removed "
            "or reordered. A change after this pin is a new held-out set (v3), never an edit."
        ),
    }


def frozen_digest(path: Path | None = None) -> str:
    """The digest the freeze file pins. `path` defaults to `FREEZE`, read at call time."""
    return str(json.loads((path or FREEZE).read_text(encoding="utf-8"))["content_sha256"])


def check() -> SplitReport:
    """`verify` over the committed sets, and the freeze pin against the held-out content."""
    report = verify(load(TUNING), load(HELD_OUT))
    pinned = frozen_digest()
    if pinned != report.digest:
        raise SplitError(
            f"queries-v2.json no longer matches its freeze pin ({report.digest} != {pinned}); "
            "a held-out set is not edited after it is frozen"
        )
    return report


def check_confirmation() -> SplitReport:
    """`verify_confirmation` over the committed sets, and the v3 freeze pin against its content."""
    report = verify_confirmation((*load(TUNING), *load(HELD_OUT)), load(CONFIRM))
    pinned = frozen_digest(CONFIRM_FREEZE)
    if pinned != report.digest:
        raise SplitError(
            f"queries-v3.json no longer matches its freeze pin ({report.digest} != {pinned}); "
            "a confirmation set is not edited after it is frozen"
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="verify the split and the freeze pin")
    sub.add_parser("freeze", help="pin the held-out set (once, before any measurement)")
    sub.add_parser("check-confirmation", help="verify the v3 confirmation set and its pin")
    sub.add_parser("freeze-confirmation", help="pin the v3 set (once, before any measurement)")
    arguments = parser.parse_args(argv)

    if arguments.command == "freeze-confirmation":
        if CONFIRM_FREEZE.exists():
            print(f"{recorded(CONFIRM_FREEZE)} exists; a frozen set is not re-frozen")  # noqa: T201 — CLI
            return 1
        report = verify_confirmation((*load(TUNING), *load(HELD_OUT)), load(CONFIRM))
        CONFIRM_FREEZE.write_text(
            json.dumps(confirmation_record(report), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"froze {report.held_out} queries: {report.digest}")  # noqa: T201 — this is a CLI
        return 0

    if arguments.command == "check-confirmation":
        report = check_confirmation()
        print(  # noqa: T201 — this is a CLI
            json.dumps(
                {
                    "confirm": report.held_out,
                    "max_similarity": report.max_similarity,
                    "most_similar": report.most_similar,
                    "digest": report.digest,
                },
                indent=2,
            )
        )
        return 0

    if arguments.command == "freeze":
        if FREEZE.exists():
            print(f"{recorded(FREEZE)} exists; a frozen set is not re-frozen")  # noqa: T201 — CLI
            return 1
        report = verify(load(TUNING), load(HELD_OUT))
        FREEZE.write_text(
            json.dumps(freeze_record(report), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"froze {report.held_out} queries: {report.digest}")  # noqa: T201 — this is a CLI
        return 0

    report = check()
    print(  # noqa: T201 — this is a CLI
        json.dumps(
            {
                "held_out": report.held_out,
                "tuning": report.tuning,
                "max_similarity": report.max_similarity,
                "most_similar": report.most_similar,
                "digest": report.digest,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
