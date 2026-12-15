"""Materialise §33.1 item 1's acceptance corpus from public sources (§10.3.4, §22.1).

```
uv run --group bakeoff python -m tools.ocr_corpus --out eval/ocr/acceptance-v1
```

**The corpus is fetched, never committed.** Every source below carries its own licence and
belongs to the group that published it; Eulen redistributes none of it. The same posture
`eval/gold/README.md` records for material this project did not author — what is committed
is the *recipe* and the *measurement*, so a score can be reproduced without the repository
becoming a mirror of somebody else's dataset.

**What the set has to cover, and why each bucket is not optional.** §33.1 item 1 asks for
reading order, text fidelity and table structure; §7.6 adds handwriting because handwritten
notes are a day-one accepted type; §22.1 makes English and MSA equal, so an engine scored in
one of them is unscored. `CaseSet.validate` refuses a set that misses any of that, which is
what stops a convenient subset producing a number that reads like evidence.

- **Arabic, typeset, born-digital** — KITAB-Bench `hindawi`. Book pages rendered from
  digital sources: §33.1's "~10 digital Arabic PDFs", at page scale.
- **Arabic, typeset, scanned** — KITAB-Bench `historicalbooks`. Real scans of real books,
  which is the shape the scanning operation will produce.
- **Arabic, tables** — Misraj-DocOCR (Apache-2.0). Structured documents whose ground truth
  is Markdown, so cells are recoverable for §33.1's third measure.
- **Arabic, handwritten** — KITAB-Bench `khatt` (MIT). §7.6's mandatory bar, in the language
  that carries the risk.
- **English, typeset and tables** — the getomni-ai OCR benchmark. Real English documents,
  including photographed captures, with Markdown ground truth. The control: an engine bad
  in both languages is broken rather than Arabic-blind.
- **English, handwritten** — IAM lines. The control for §7.6's bar, so a handwriting failure
  can be told apart from an Arabic one.

**KITAB-Bench and Misraj-DocOCR are the two assets §33.1 item 1 names by name.** What it
also names — 20–30 real scanned *Jordanian* textbook pages including phone captures — comes
from the scanning operation and does not exist (plan §0.5). `historicalbooks` is the closest
real substitute: genuine scans of genuine Arabic books, at page scale, with the artefacts a
scanner produces. It is a substitute, and the report says so rather than letting a reader
assume otherwise.

**Sourcing follows `ARABIC_OCR_CORPUS_SOURCING.md`, the Arcif/e-Marefa investigation.**
Its conclusion is that e-Marefa's full text is subscription-only with no programmatic route,
so it cannot be lawfully reproduced into a measurement corpus and is excluded; Arcif supplies
the *frame* — which Arabic academic journals and disciplines are canonical — without being a
content source itself. The buckets below are the lawfully-accessible Arabic material that
fills those disciplines: KITAB-Bench's own collections, whose upstream items are Arabic books
and journals. Nothing here is fetched from a subscription database.

**Every case carries its `capture` — `native-digital` or `scan` — and its pixel `sha256`.** The
capture is provenance, set by the bucket rather than inferred from an image, and the report
never averages across it: a scan and a born-digital page are different questions (§10.3.2) and
a single mean over both is how a reader concludes an engine that reproduces a text layer can
read paper. The digest ties a scored row to the exact bytes, one layer below the case-set
fingerprint.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, NoReturn

CASES_FILE: Final = "cases.json"

SOURCING_FILE: Final = "ARABIC_OCR_CORPUS_SOURCING.md"
"""Where the corpus's sourcing decision is written down — the Arcif/e-Marefa investigation and
the lawful-access conclusion it reached. Recorded in `cases.json` so a reader of a case set can
find the reasoning without searching, and so a future bucket change is measured against it."""


EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

MINIMUM_TRUTH_CHARACTERS: Final = 30
"""Below this, a case measures noise rather than an engine.

A ten-character ground truth turns one misread letter into a 10% fidelity swing, so a set
built from fragments would report differences between engines that are differences between
samples.

Thirty rather than something longer because a **handwriting line is the unit both KHATT and
IAM publish**, and typical lines run 30–90 characters. Raising the floor to page scale would
empty the two buckets §7.6 makes mandatory. The answer to short samples is more of them, not
a higher floor, so the handwriting buckets carry the largest counts below.
"""

MAXIMUM_TRUTH_CHARACTERS: Final = 6_000
"""Above this, a case is a whole chapter and the hosted engines' output cap decides the
score rather than their recognition. Bounding the truth keeps every candidate answering the
same question."""


@dataclass(frozen=True, slots=True)
class Bucket:
    """One slice of the corpus, and where it comes from."""

    name: str
    dataset: str
    language: str
    modality: str
    truth_column: str
    count: int
    licence: str
    note: str
    capture: str = "scan"
    """How this bucket's pages reached the engine: `native-digital` or `scan`.

    **Provenance rather than a guess from pixels**, and it is what the report's `by_capture`
    breakdown reads. A bucket whose rows carry a text layer is born-digital; one scanned from
    paper carries the scanner's artefacts. The value is a bucket property because that is the
    most specific true statement available — a single source that mixes both (the English
    document set publishes digital pages and phone captures under one label) has to choose, and
    says so in its `note` rather than letting the split read as exact when it is dominant.
    """
    image_column: str = "image"
    split: str = "train"
    rows_format: str = "markdown"
    """Where a table bucket's cells come from: `markdown` pipe tables, or `records` — a
    JSON object of row dictionaries, which is how the Arabic table source publishes them."""

    keep: Callable[[dict[str, Any]], bool] | None = None
    """An optional per-row predicate, for a source that carries more than one bucket.

    The English document set publishes its own `metadata.format`, so the typeset and table
    buckets are two filters over one download rather than two datasets — which is also what
    keeps them comparable: same capture pipeline, same annotation standard, differing only
    in the thing being measured.
    """


BUCKETS: Final[tuple[Bucket, ...]] = (
    Bucket(
        name="ar-digital",
        dataset="ahmedheakl/arocrbench_hindawi",
        language="ar",
        modality="typeset",
        truth_column="text",
        count=12,
        licence="KITAB-Bench (ACL 2025); Hindawi books are CC-BY upstream",
        note="Born-digital Arabic book pages at 612x792 — the cleanest Arabic typeset case.",
        capture="native-digital",
    ),
    Bucket(
        name="ar-scanned",
        dataset="ahmedheakl/arocrbench_historicalbooks",
        language="ar",
        modality="typeset",
        truth_column="answer",
        count=12,
        licence="KITAB-Bench (ACL 2025)",
        note="Real scans of real Arabic books — the closest available stand-in for the "
        "scanning operation's output, which does not exist yet (plan §0.5).",
    ),
    Bucket(
        name="ar-print",
        dataset="ahmedheakl/arocrbench_arabicocr",
        language="ar",
        modality="typeset",
        truth_column="text",
        count=12,
        licence="KITAB-Bench (ACL 2025)",
        note="Arabic print from a second collection, at region rather than page scale — the "
        "typography and scan-quality spread that a single book source cannot supply. Real "
        "paper, so `scan`.",
    ),
    Bucket(
        name="ar-history",
        dataset="ahmedheakl/arocrbench_historyar",
        language="ar",
        modality="typeset",
        truth_column="text",
        count=10,
        licence="KITAB-Bench (ACL 2025)",
        note="Historical Arabic print — Arcif's Humanities/History discipline, and the typeface "
        "and line-density variation the book buckets do not carry. (Its sibling "
        "`arocrbench_adab` was tried and dropped: its rows are line crops shorter than the "
        "corpus's minimum truth, so it filled zero cases rather than a thin one.)",
    ),
    Bucket(
        name="ar-tables",
        dataset="ahmedheakl/arocrbench_tables",
        language="ar",
        modality="table",
        truth_column="data",
        rows_format="records",
        count=10,
        licence="KITAB-Bench (ACL 2025)",
        note="Arabic financial and data tables rendered at 1200x800, with the cell values "
        "published as structured records — so §33.1's table measure counts recovered cells "
        "rather than scoring a page that merely happens to contain one.",
        capture="native-digital",
    ),
    Bucket(
        name="ar-handwritten",
        dataset="ahmedheakl/arocrbench_khatt",
        language="ar",
        modality="handwritten",
        truth_column="text",
        count=16,
        licence="mit",
        note="KHATT handwritten Arabic lines — §7.6's mandatory bar in the language that "
        "carries the risk.",
    ),
    Bucket(
        name="ar-handwritten-paragraph",
        dataset="ahmedheakl/arocrbench_khattparagraph",
        language="ar",
        modality="handwritten",
        truth_column="answer",
        count=12,
        licence="KITAB-Bench (ACL 2025)",
        note="KHATT paragraphs rather than lines — the paragraph granularity a student's "
        "scanned notes actually arrive at, and the one whose upstream ground truth was "
        "corrected on 2026-08-10 (the dataset card records it).",
    ),
    Bucket(
        name="en-typeset",
        dataset="getomni-ai/ocr-benchmark",
        split="test",
        language="en",
        modality="typeset",
        truth_column="true_markdown_output",
        count=12,
        licence="getomni-ai OCR benchmark, public",
        keep=lambda row: _format_of(row) != "TABLE",
        note="Real English documents — letters, forms, reports, including photographed "
        "captures — with Markdown ground truth. The control for the typeset lane. **Mixed "
        "provenance**: it publishes digital pages and phone captures under one label, so its "
        "capture is labelled `scan`, the harder of the two.",
    ),
    Bucket(
        name="en-tables",
        dataset="getomni-ai/ocr-benchmark",
        split="test",
        language="en",
        modality="table",
        truth_column="true_markdown_output",
        count=10,
        licence="getomni-ai OCR benchmark, public",
        keep=lambda row: _format_of(row) == "TABLE",
        note="The table measure needs both languages for the same reason every other "
        "measure does (§22.1): a table score in one language alone is unscored.",
    ),
    Bucket(
        name="en-handwritten",
        dataset="Teklia/IAM-line",
        language="en",
        modality="handwritten",
        truth_column="text",
        count=16,
        licence="IAM Handwriting Database, research use",
        note="IAM handwritten English lines — the control for §7.6's bar, so a handwriting "
        "failure can be told from an Arabic failure.",
    ),
)
"""The corpus, as buckets rather than as a file list.

Counts are small on purpose. §33.1 item 1 budgets this experiment at three to four days of
*human* effort, and the number that matters is whether the engines separate — which a few
dozen pages per bucket settles, while several hundred would multiply the hosted candidates'
cost without moving the ranking. The report carries `n` per cell so a reader can judge the
weight of each number rather than take the mean on trust.
"""

_LATIN: Final = re.compile(r"[A-Za-z]")
_ARABIC: Final = re.compile(r"[؀-ۿ]")


_TABLE_ROW: Final = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_RULE: Final = re.compile(r"^[\s|:-]+$")


def _format_of(row: dict[str, Any]) -> str:
    """The document format a source declares for one row, or `""`."""
    raw = row.get("metadata")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return ""
    return str((raw or {}).get("format", "")) if isinstance(raw, dict) else ""


def table_rows(markdown: str) -> tuple[tuple[str, ...], ...]:
    """The cells of every pipe table in a Markdown ground truth (§33.1 item 1).

    **Without this the table measure scores nothing.** `bakeoff.table_structure` counts how
    many of a table's cells are recoverable from what an engine produced, and a case that
    carried no cells would return `1.0` for every engine — a full mark for a measurement
    nobody took, which is exactly the shape of number this whole harness exists to refuse.

    Alignment rules (`|---|---|`) are dropped, emphasis markers are stripped, and empty cells
    are discarded: what is being measured is whether the *content* survived recognition, not
    whether an engine reproduced somebody's Markdown styling.
    """
    rows: list[tuple[str, ...]] = []
    for line in markdown.splitlines():
        match = _TABLE_ROW.match(line)
        if match is None or _TABLE_RULE.fullmatch(match.group(1)):
            continue
        cells = tuple(
            " ".join(cell.replace("*", "").replace("`", "").split())
            for cell in match.group(1).split("|")
        )
        kept = tuple(cell for cell in cells if cell)
        if kept:
            rows.append(kept)
    return tuple(rows)


def _looks_like(text: str, language: str) -> bool:
    """Whether this row's truth is actually in the language its bucket claims.

    A dataset's own labelling is not evidence about a row — the same lesson §10.7.1 records
    for OpenAlex and DOAJ, where both upstream Arabic flags turned out to be noisy. A bucket
    that quietly filled with the wrong script would make the per-language split meaningless,
    which is the one thing §22.1 needs this corpus to get right.
    """
    letters = len(_LATIN.findall(text)) + len(_ARABIC.findall(text))
    if letters < MINIMUM_TRUTH_CHARACTERS // 2:
        return False
    share = len(_ARABIC.findall(text)) / letters
    return share > 0.5 if language == "ar" else share < 0.2


def _usable(text: str) -> bool:
    body = " ".join(unicodedata.normalize("NFC", text).split())
    return MINIMUM_TRUTH_CHARACTERS <= len(body) <= MAXIMUM_TRUTH_CHARACTERS


def _json_text(value: Any) -> str:
    """One ground-truth field as the text it represents.

    **A field can be a JSON-encoded string rather than a string**, and the difference is
    invisible until it corrupts a score: the English document set publishes its Markdown
    wrapped in quotes with `\\n` as two characters, so reading it raw gives a truth full of
    literal backslash-n that no engine will ever produce — every candidate then loses the same
    marks for the same non-reason, which looks like agreement and is measurement error.
    """
    text = str(value or "")
    if text.startswith('"') and text.endswith('"') and len(text) > 1:
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(decoded, str):
            return decoded
    return text


def _records(value: Any) -> tuple[tuple[str, ...], ...]:
    """Table cells from a JSON object of row dictionaries.

    The Arabic table source publishes `{"<heading>": [{column: cell, ...}, ...]}`. The
    header row is the first record's keys, because that is what a reader sees at the top of
    the rendered table and therefore what an engine has to recover.
    """
    payload = value
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return ()
    if not isinstance(payload, dict):
        return ()

    rows: list[tuple[str, ...]] = []
    for records in payload.values():
        if not isinstance(records, list):
            continue
        dicts = [r for r in records if isinstance(r, dict)]
        if not dicts:
            continue
        headers = tuple(str(k) for k in dicts[0])
        if headers:
            rows.append(headers)
        for record in dicts:
            cells = tuple(" ".join(str(v).split()) for v in record.values())
            if any(cells):
                rows.append(cells)
    return tuple(rows)


def _truth_of(row: dict[str, Any], bucket: Bucket) -> str:
    """What this row should read as, in the form an engine could produce.

    For a `records` table that is the **cell text**, not the JSON that carries it: an OCR
    engine looking at a rendered table returns the values a reader sees, and scoring it
    against braces and quotation marks would measure serialisation rather than recognition.
    """
    if bucket.modality == "table" and bucket.rows_format == "records":
        cells = [cell for line in _records(row.get(bucket.truth_column)) for cell in line]
        return " ".join(" ".join(cells).split())
    return " ".join(_json_text(row.get(bucket.truth_column)).split())


def _rows_of(row: dict[str, Any], bucket: Bucket) -> tuple[tuple[str, ...], ...]:
    """This row's table cells, by whichever route its source publishes them."""
    if bucket.rows_format == "records":
        return _records(row.get(bucket.truth_column))
    return table_rows(_json_text(row.get(bucket.truth_column)))


def _fill(
    bucket: Bucket,
    pages: Path,
    cases: list[dict[str, Any]],
    load_dataset: Any,
    *,
    attempts: int = 3,
) -> tuple[int, str]:
    """Fill one bucket, and report rather than raise when its source will not answer.

    **One source failing never loses the others.** The Hub returns a 504 often enough that a
    run which aborted on the first one would rarely complete, and the same reasoning
    `knowledge/ingestion/manifest.py` records for a malformed manifest line applies here: the
    other buckets are real work that a transient gateway error must not discard. A bucket
    that could not be filled is recorded in the provenance with its error, so a thin set is
    visible in the report rather than inferred from a small `n`.

    `CaseSet.validate` is the backstop: if a failure empties a bucket §7.6 or §22.1 makes
    mandatory, the bake-off refuses to run at all rather than scoring what is left.
    """
    for attempt in range(1, attempts + 1):
        taken = 0
        seen = 0
        try:
            # Read undecoded, and each kept image decoded here by its own feature. `datasets`
            # otherwise decodes every row on a pool of 32 non-daemon threads that it never shuts
            # down when a stream is left part-read, as every bucket here is: the set was written
            # and the process then never exited (CI run 49599281093 sat at interpreter shutdown
            # until its two-hour limit). The feature's `decode_example` is the decoder that pool
            # runs, so the pixels are the ones the library would have produced.
            stream = load_dataset(bucket.dataset, split=bucket.split, streaming=True).decode(False)
            decoder = dataclasses.replace(stream.features[bucket.image_column], decode=True)
            for row in stream:
                seen += 1
                if taken >= bucket.count or seen > bucket.count * 30:
                    break
                if bucket.keep is not None and not bucket.keep(row):
                    continue
                truth = _truth_of(row, bucket)
                if not _usable(truth) or not _looks_like(truth, bucket.language):
                    continue
                raw = row.get(bucket.image_column)
                if raw is None:
                    continue
                image = decoder.decode_example(raw)

                identifier = f"{bucket.name}-{taken:03d}"
                path = pages / f"{identifier}.png"
                image.convert("RGB").save(path, format="PNG")
                case: dict[str, Any] = {
                    "id": identifier,
                    "language": bucket.language,
                    "modality": bucket.modality,
                    "capture": bucket.capture,
                    "source": f"pages/{path.name}",
                    # The digest of the exact pixels this case scored, so a table can be tied
                    # to the bytes that produced it — the reproducibility §10.3.4 asks a
                    # report to carry, one layer below the case-set fingerprint.
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "truth": truth,
                }
                if bucket.modality == "table":
                    cells = _rows_of(row, bucket)
                    if not cells:
                        # A table case with no recoverable cells would score a vacuous 1.0
                        # on the measure it exists for. Skipped rather than admitted.
                        path.unlink(missing_ok=True)
                        continue
                    case["truth_rows"] = [list(cells_row) for cells_row in cells]
                cases.append(case)
                taken += 1
        except Exception as error:
            if attempt == attempts:
                return taken, f"{type(error).__name__} after {attempt} attempts"
            time.sleep(5 * attempt)
            continue
        return taken, ""
    return 0, "unreachable"


def build(destination: Path, *, buckets: tuple[Bucket, ...] = BUCKETS) -> dict[str, Any]:
    """Fetch every bucket into `destination` and write its `cases.json`.

    Streams rather than downloading whole parquet shards: the corpus needs a few dozen rows
    per bucket and the shards run to gigabytes, so a full download would spend hours to
    discard almost all of it.
    """
    from datasets import load_dataset

    destination.mkdir(parents=True, exist_ok=True)
    pages = destination / "pages"
    pages.mkdir(exist_ok=True)

    cases: list[dict[str, Any]] = []
    provenance: list[dict[str, Any]] = []

    for bucket in buckets:
        taken, failure = _fill(bucket, pages, cases, load_dataset)
        provenance.append(
            {
                "bucket": bucket.name,
                "dataset": bucket.dataset,
                "licence": bucket.licence,
                "requested": bucket.count,
                "taken": taken,
                "capture": bucket.capture,
                "note": bucket.note,
                **({"error": failure} if failure else {}),
            }
        )
        state = failure or f"{taken}/{bucket.count}"
        sys.stdout.write(f"{bucket.name:16s} {state:30s} {bucket.dataset}\n")

    document = {
        "name": destination.name,
        "sourcing": SOURCING_FILE,
        "provenance": provenance,
        "cases": cases,
    }
    (destination / CASES_FILE).write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return document


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the OCR acceptance corpus.")
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args(argv)

    try:
        document = build(arguments.out)
    except Exception as error:
        sys.stderr.write(f"The corpus could not be built: {type(error).__name__}: {error}\n")
        return EXIT_UNRUNNABLE

    sys.stdout.write(f"\n{len(document['cases'])} cases written to {arguments.out}\n")
    return EXIT_OK


def finish(code: int) -> NoReturn:
    """End the process once the set is written, whatever threads the download left behind.

    The streaming stack under `load_dataset` leaves non-daemon threads running after its
    iterators are abandoned part-read — its decode pool, and on Linux others besides — and the
    interpreter waits for every one at exit. The set was written and the process then never
    exited, twice, until CI's two-hour limit (runs 49599281093 and 49633500407). Everything this
    tool produces is on disk by the time `main` returns, so the process ends there, after
    flushing, and names any threads it left so a later run can see what they were.
    """
    lingering = sorted(
        thread.name
        for thread in threading.enumerate()
        if thread is not threading.main_thread() and not thread.daemon
    )
    if lingering:
        sys.stderr.write(f"ending with {len(lingering)} library thread(s) left: {lingering}\n")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    finish(main())
