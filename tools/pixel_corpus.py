"""Materialise §33.1 item 5's evaluation corpus: book-length documents as PDFs, questions
people wrote, and the pages that answer them — in both languages (§33.1, §22.1).

```
uv run --group ingest python -m tools.pixel_corpus --out eval/pixel/books-v1
```

**What item 5 needs, and why nothing smaller will do.** The experiment ranks the *pages* of
long documents, so the corpus needs whole books rather than sampled pages (within-book
discrimination is the hard case a library poses), queries written by people (a query derived
from a page's own text is lexical by construction and decides the comparison for the OCR arm
before it is run — the synthesised-gold-set failure §32.45 rules out), and page-level labels
that include table and figure evidence, because that is where PixelRAG's reported gain lives.

**English — ViDoRe V3, human queries only.** Illuin's benchmark ships whole enterprise
documents (textbooks, books, reports, technical manuals) with every page, the exact source
PDFs, graded page-level relevance from about 12,000 hours of annotation, and a per-query
`query_generator` field. Roughly half of its queries were written by people and half
synthesised; only `human` ones are kept, so no query here was written by a model. Every
subset used is CC BY 4.0, and each document's own licence is carried into the manifest.

**Arabic — TyDi QA, rendered from the revision its annotators read.** No Arabic dataset pairs
book-length documents with human-written queries and page labels; this was searched for and
is recorded in `eval/launch/pixel_retrieval.json`. TyDi QA's Arabic questions are the closest
existing asset: written by native speakers *who did not know the answer*, then answered by
an annotator who read the whole Wikipedia article and marked the passage that answers it. The
articles chosen are the long ones that carry the most questions, so each is a document with
many queries over many pages. Each is printed to A4 from the Wikipedia revision whose text
best matches TyDi's own copy, which is what makes the annotated passage a page on that PDF.

**Pages are located from the PDF itself, never from the text arm.** A passage is placed by the
pages whose words cover its opening and its closing words. Words are compared by their sorted
letters, because Chrome's PDF text layer stores Arabic in visual order — `سنة` reads back as
`ةنس` and `الأول` as `األول` — and a sorted key is identical either way. Locating through
Docling (the text arm's parser) instead would silently drop exactly the questions whose pages
the text arm reads worst, which is a thumb on the scale for the arm under comparison.

**The corpus is fetched, not vendored.** PDFs live under `pdfs/` (gitignored); what is
committed is the recipe and `manifest.json` — documents, queries, labels and provenance —
which both sources' licences permit redistributing with attribution.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import json
import re
import shutil
import sys
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import unquote

MANIFEST_FILE: Final = "manifest.json"
PDF_DIRECTORY: Final = "pdfs"

EXIT_OK: Final = 0
EXIT_UNRUNNABLE: Final = 2

AGENT: Final = "EulenEval/1.0 (retrieval evaluation; https://github.com/aimware-ai/eulen-backend)"
"""Wikimedia's API etiquette asks every client to identify itself and a way to reach it."""


@dataclass(frozen=True, slots=True)
class VidoreDocument:
    subset: str
    doc_id: str


VIDORE_DOCUMENTS_CONFIRMATORY: Final[tuple[VidoreDocument, ...]] = (
    # §33.1 item 5's confirmatory run (`eval/pixel/confirmatory-v1/PREREGISTRATION.md`): 12
    # ViDoRe V3 documents, disjoint from every doc_id in VIDORE_DOCUMENTS above, drawn from
    # four subsets (two never used by books-v1) so the independent corpus is not just "more of
    # the same" source. Every doc_id was checked against eval/pixel/books-v1/manifest.json
    # before this list was fixed — see the survey scripts referenced in the pre-registration.
    VidoreDocument("industrial", "TO_00-25-172CL-1"),
    VidoreDocument("industrial", "TO_00-25-203"),
    VidoreDocument("industrial", "TO_35-1-3"),
    VidoreDocument("industrial", "TO_00-5-15"),
    VidoreDocument("pharmaceuticals", "CDER_New_Drugs_Program_2019_Update"),
    VidoreDocument("pharmaceuticals", "CDER_Office_of_Surveillance_and_Epidemiology_2018_Update"),
    VidoreDocument("pharmaceuticals", "Presentation_CDER_2016_Update_for_Rare_Diseases"),
    VidoreDocument(
        "pharmaceuticals",
        "Presentation_Douglas_Throckmorton_FDAs_Role_in_Confronting_the_Opioid_Epidemic",
    ),
    VidoreDocument("hr", "employment_and_social_developments_in_europe-KE0125067ENN"),
    VidoreDocument("hr", "a_demographic_perspective_on_the_future_of_european-KJ0125152ENN"),
    VidoreDocument("energy", "plan_ressources_photovoltaique_0"),
    VidoreDocument("energy", "actualisation_2022_du_potentiel_hydroelectrique_francais"),
)
"""The English half of the confirmatory corpus: 12 documents, none shared with books-v1."""

VIDORE_DOCUMENTS: Final[tuple[VidoreDocument, ...]] = (
    # Two university textbooks (OpenStax) and two scholarly books (Springer open access): the
    # book case proper.
    VidoreDocument("computer_science", "Introduction_to_Computer_Science"),
    VidoreDocument("computer_science", "Introduction_to_Python_Programming"),
    VidoreDocument("pharmaceuticals", "drug_resistance_book"),
    VidoreDocument("pharmaceuticals", "medicine_vaccine_book"),
    # Long reports dense with tables and charts — every EU HR report of 30 pages or more.
    VidoreDocument("hr", "annual_report_on_intra-eu_labour_mobility-KE0125029ENN"),
    VidoreDocument("hr", "employment_and_social_developments_in_europe_2024-KEBD24002ENN"),
    VidoreDocument("hr", "european_network_of_public_employment_services_annual-KE0124024ENN"),
    VidoreDocument("hr", "joint_employment_report_2025-KE0125018ENN"),
    VidoreDocument("hr", "recruitment_working_conditions_career_development-KI0124000ENN"),
    VidoreDocument("hr", "research_perspectives_on_the_future_of_work-KI0124087ENN"),
    VidoreDocument("hr", "undeclared_care_work_in_the_eu-TJ0125004ENN"),
    VidoreDocument("hr", "future-oriented_occupations_in_the_eu-KE0125043ENN"),
    VidoreDocument("hr", "labour_market_and_wage_developments_in_europe-KEBN24001ENN"),
    VidoreDocument("hr", "posting_of_workers-KE0224850ENN"),
    VidoreDocument("hr", "estimating_labour_market_transitions_and_skills_investment-KE0125066ENN"),
    VidoreDocument(
        "hr", "access_for_domestic_workers_to_labour_and_social_protection-KE0124002ENN"
    ),
    # Technical manuals — diagrams, procedure tables — chosen by human queries per page.
    VidoreDocument("industrial", "TO_36-1-191"),
    VidoreDocument("industrial", "TO_32-1-101"),
    VidoreDocument("industrial", "TO_00-25-172"),
    VidoreDocument("industrial", "TO_1-1A-9"),
    VidoreDocument("industrial", "AFD-100607-009"),
    VidoreDocument("industrial", "TO_00-25-172CL-5"),
    VidoreDocument("industrial", "TO_00-25-172CL-3"),
    VidoreDocument("industrial", "TO_00-25-172CL-4"),
    VidoreDocument("industrial", "TO_1-1-700"),
)
"""The English half: 25 documents, all whole, all with human-written queries."""

TYDI_DATASET: Final = "google-research-datasets/tydiqa"
TYDI_LANGUAGES: Final[dict[str, str]] = {"ar": "arabic", "en": "english"}
WIKIPEDIA_ARTICLES: Final = 25
MINIMUM_ARTICLE_CHARACTERS: Final = 20_000
"""Long articles only — about ten printed pages and up — so a question has to be found
among a document's own pages, not just picked out from other documents."""

SNAPSHOT_CANDIDATES: Final = ("2019-01-01", "2019-04-01", "2018-10-01", "2019-07-01")
"""Revisions tried for each article, in order of preference on a tie.

TyDi's paper says only that each language's articles come from "an atomic Wikipedia
snapshot". Measured against its own text, the matching revisions fall before September 2019
(`eval/launch/pixel_retrieval.json`), so the candidates stay inside that window."""

WINDOW: Final = 25
"""Word keys taken from each end of a passage to locate it."""

HEAD_FLOOR: Final = 0.6
TAIL_FLOOR: Final = 0.4
MARGIN: Final = 0.15
"""Acceptance for a located passage: its opening words must be at least 60% present on the
page chosen, and by a clear margin over the next-best page, or the passage is not placed.
The closing words' floor is lower because a revision's small edits accumulate towards the end
of a long passage; where they miss it, only the opening page is labelled."""

_TASHKEEL: Final = re.compile(r"[ً-ٰٟـ]")
_WORD: Final = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class Relevant:
    document: str
    page: int
    """1-based, as a reader counts pages."""

    grade: int = 1


@dataclass(frozen=True, slots=True)
class Query:
    id: str
    language: str
    text: str
    evidence: tuple[str, ...]
    """What the answer is found in: `text`, `table`, `chart`, `infographic`, `image`."""

    relevant: tuple[Relevant, ...]
    source: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Document:
    id: str
    language: str
    title: str
    kind: str
    pages: int
    pdf: str
    sha256: str
    licence: str
    source: dict[str, Any] = field(default_factory=dict)


# -------------------------------------------------------------------- pure helpers ---


def word_keys(text: str) -> list[str]:
    """Order-free keys for the words of `text`: NFKC, no tashkeel or tatweel, letters sorted.

    A word stored reversed, or with its lam-alef ligature split, yields the same key as the
    word in logical order — which is what lets a passage be found in a text layer that
    records Arabic visually. Words under three letters are dropped: they are the particles
    every page shares, and they would only blur which page is which.
    """
    normal = _TASHKEEL.sub("", unicodedata.normalize("NFKC", text)).casefold()
    return ["".join(sorted(word)) for word in _WORD.findall(normal) if len(word) >= 3]


def coverage(window: Sequence[str], page: collections.Counter[str]) -> float:
    """The share of `window`'s words that `page` holds, counting repeats."""
    wanted = collections.Counter(window)
    total = sum(wanted.values())
    if total == 0:
        return 0.0
    return sum(min(count, page[key]) for key, count in wanted.items()) / total


@dataclass(frozen=True, slots=True)
class Located:
    first: int
    last: int
    head: float
    tail: float | None


def locate(passage: str, pages: Sequence[collections.Counter[str]]) -> Located | None:
    """The pages a passage runs across, or `None` when it cannot be placed confidently.

    The opening words pick the first page; the closing words pick the last, when they are
    found clearly enough, at or after the first and within the next two pages. A passage
    whose opening is not clearly on one page is refused rather than guessed.
    """
    words = word_keys(passage)
    if len(words) < 5 or not pages:
        return None
    head, tail = words[:WINDOW], words[-WINDOW:]
    heads = [coverage(head, page) for page in pages]
    first = max(range(len(pages)), key=heads.__getitem__)
    runner_up = max((score for i, score in enumerate(heads) if i != first), default=0.0)
    if heads[first] < HEAD_FLOOR or heads[first] - runner_up < MARGIN:
        return None
    tails = [coverage(tail, page) for page in pages]
    candidates = range(first, min(first + 3, len(pages)))
    last = max(candidates, key=tails.__getitem__)
    if tails[last] < TAIL_FLOOR:
        return Located(first=first, last=first, head=heads[first], tail=None)
    return Located(first=first, last=last, head=heads[first], tail=tails[last])


def majority_passage(votes: Sequence[int]) -> int | None:
    """The passage the annotators chose, or `None` when there is no answer or no agreement.

    TyDi's training questions carry one annotation and its development questions three. One
    annotation is taken as given; of three, at least two must name the same passage — a
    question the annotators could not agree on has no single page to be scored against.
    """
    answered = [vote for vote in votes if vote >= 0]
    if not answered:
        return None
    counts = collections.Counter(answered)
    passage, count = counts.most_common(1)[0]
    if len(answered) > 1 and count < 2:
        return None
    return passage


def passage_text(plaintext: str, start: int, end: int) -> str:
    """A TyDi passage, which is addressed by UTF-8 byte offsets rather than characters."""
    return plaintext.encode("utf-8")[start:end].decode("utf-8", "replace")


def query_id(source: str, text: str) -> str:
    return f"{source}-{hashlib.sha1(text.encode('utf-8')).hexdigest()[:12]}"


def evidence_of(content_types: Iterable[str] | None) -> tuple[str, ...]:
    """ViDoRe's content types as this corpus names them, `n/a` annotations dropped."""
    names = {str(kind).strip().lower() for kind in content_types or ()}
    kept = sorted(name for name in names if name and not name.startswith("n/a"))
    return tuple(kept) or ("text",)


def select_vidore_queries(
    queries: Sequence[dict[str, Any]],
    qrels: Sequence[dict[str, Any]],
    pages: dict[int, tuple[str, int]],
    documents: frozenset[str],
    *,
    subset: str,
) -> tuple[list[Query], collections.Counter[str]]:
    """ViDoRe's English, human-written queries whose every relevant page is in `documents`.

    A query with relevance outside the selected documents is dropped rather than trimmed: a
    trimmed query would be scored against fewer pages than its annotators judged relevant,
    and any arm that found one of the removed pages would be marked wrong for being right.
    """
    dropped: collections.Counter[str] = collections.Counter()
    judged: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
    for row in qrels:
        if int(row["score"]) > 0:
            judged[row["query_id"]].append((int(row["corpus_id"]), int(row["score"])))

    selected: list[Query] = []
    for row in queries:
        if row["language"] != "english":
            continue
        if row["query_generator"] != "human":
            dropped["not_human_written"] += 1
            continue
        relevant = judged.get(row["query_id"], [])
        if not relevant:
            dropped["no_relevant_page"] += 1
            continue
        located = [(pages[corpus_id], grade) for corpus_id, grade in relevant]
        if any(document not in documents for (document, _), _ in located):
            dropped["relevance_outside_selection"] += 1
            continue
        selected.append(
            Query(
                id=query_id(f"vidore-{subset}", row["query"]),
                language="en",
                text=row["query"],
                evidence=evidence_of(row.get("content_type")),
                relevant=tuple(
                    sorted(
                        {
                            Relevant(document=document, page=page + 1, grade=grade)
                            for (document, page), grade in located
                        },
                        key=lambda item: (item.document, item.page),
                    )
                ),
                source={"dataset": f"vidore/vidore_v3_{subset}", "query_id": row["query_id"]},
            )
        )
    return selected, dropped


def fingerprint(documents: Sequence[dict[str, Any]], queries: Sequence[dict[str, Any]]) -> str:
    """A digest of what the corpus contains, independent of when or where it was built.

    Taken over the manifest's own JSON rather than over the dataclasses, because the corpus is
    assembled from parts that were written to disk by earlier runs — so the thing fingerprinted
    is the thing published, with nothing re-derived on the way.
    """
    payload = json.dumps(
        {
            "documents": [(d["id"], d["sha256"], d["pages"]) for d in documents],
            "queries": [(q["id"], q["text"], q["relevant"]) for q in queries],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------- the English half ---


def _commit(repository: str) -> str:
    """The dataset's current commit, which every read of it is then pinned to."""
    from huggingface_hub import HfApi

    commit = HfApi().dataset_info(repository).sha
    if commit is None:
        raise LookupError(f"{repository}: the Hub returned no commit to pin to")
    return commit


def _parquet(filesystem: Any, repository: str, revision: str, prefix: str) -> list[str]:
    from huggingface_hub import HfApi

    files = HfApi().list_repo_files(repository, repo_type="dataset", revision=revision)
    return [
        f"datasets/{repository}@{revision}/{name}"
        for name in files
        if name.startswith(prefix) and name.endswith(".parquet")
    ]


def _read(
    filesystem: Any, paths: Sequence[str], columns: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq

    wanted = list(columns) if columns else None
    rows: list[dict[str, Any]] = []
    for path in paths:
        with filesystem.open(path, "rb") as handle:
            # Streamed in batches rather than read whole. A `corpus` shard carries every page
            # as an image and runs to gigabytes; `read_table` would hold all of one file's
            # selected columns at once, and on a machine with a couple of gigabytes free that
            # is the difference between a build that finishes and a process that is killed.
            for batch in pq.ParquetFile(handle).iter_batches(columns=wanted, batch_size=2048):
                rows.extend(batch.to_pylist())
    return rows


def _batches(
    filesystem: Any, path: str, columns: Sequence[str], *, size: int = 64
) -> Iterator[Any]:
    """One parquet file as Arrow record batches, so a gigabyte shard is never held whole."""
    import pyarrow.parquet as pq

    with filesystem.open(path, "rb") as handle:
        yield from pq.ParquetFile(handle).iter_batches(batch_size=size, columns=list(columns))


METADATA_COLUMNS: Final = ("doc_id", "file_name", "url", "page_number", "doc_type", "license")
QUERY_COLUMNS: Final = ("query_id", "query", "language", "query_generator", "content_type")
QREL_COLUMNS: Final = ("query_id", "corpus_id", "score")
CORPUS_COLUMNS: Final = ("corpus_id", "doc_id", "page_number_in_doc")
"""The columns each ViDoRe config is read for, and nothing else.

A `corpus` row carries its page as an image, and the other configs carry per-query prose this
build never reads. Projecting is what keeps a subset's read in megabytes: unprojected, one
`read_table` is the whole file as Python objects.
"""


def build_vidore(
    subset: str, doc_ids: Sequence[str], pdfs: Path
) -> tuple[list[Document], list[Query], dict[str, Any]]:
    """One ViDoRe subset: its documents as PDFs, and the human-written queries over them."""
    from huggingface_hub import HfFileSystem, hf_hub_download

    filesystem = HfFileSystem()
    documents: list[Document] = []
    repository = f"vidore/vidore_v3_{subset}"
    revision = _commit(repository)
    metadata = {
        row["doc_id"]: row
        for row in _read(
            filesystem,
            _parquet(filesystem, repository, revision, "documents_metadata/"),
            columns=METADATA_COLUMNS,
        )
    }
    corpus = _read(
        filesystem,
        _parquet(filesystem, repository, revision, "corpus/"),
        columns=CORPUS_COLUMNS,
    )
    pages = {
        int(row["corpus_id"]): (row["doc_id"], int(row["page_number_in_doc"])) for row in corpus
    }
    counted = collections.Counter(row["doc_id"] for row in corpus)

    for doc_id in doc_ids:
        meta = metadata[doc_id]
        source = hf_hub_download(
            repository, f"pdfs/{meta['file_name']}", repo_type="dataset", revision=revision
        )
        target = pdfs / f"{doc_id}.pdf"
        shutil.copyfile(source, target)
        page_count = _page_count(target)
        if not page_count == int(meta["page_number"]) == counted[doc_id]:
            raise ValueError(
                f"{doc_id}: the PDF has {page_count} pages, the metadata says "
                f"{meta['page_number']} and the corpus holds {counted[doc_id]}; the labels "
                "would point at the wrong pages."
            )
        documents.append(
            Document(
                id=doc_id,
                language="en",
                title=doc_id.replace("_", " "),
                kind=str(meta["doc_type"]),
                pages=page_count,
                pdf=f"{PDF_DIRECTORY}/{target.name}",
                sha256=sha256_of(target),
                licence=str(meta["license"]),
                source={
                    "dataset": repository,
                    "revision": revision,
                    "file": meta["file_name"],
                    "url": meta["url"],
                },
            )
        )

    selected, dropped = select_vidore_queries(
        _read(
            filesystem,
            _parquet(filesystem, repository, revision, "queries/"),
            columns=QUERY_COLUMNS,
        ),
        _read(
            filesystem, _parquet(filesystem, repository, revision, "qrels/"), columns=QREL_COLUMNS
        ),
        pages,
        frozenset(doc_ids),
        subset=subset,
    )
    sys.stdout.write(
        f"{repository}: {len(doc_ids)} documents, {len(selected)} queries {dict(dropped)}\n"
    )
    return (
        documents,
        selected,
        {
            "dataset": repository,
            "revision": revision,
            "kept": len(selected),
            "dropped": dict(dropped),
        },
    )


def _page_count(path: Path) -> int:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return len(document)
    finally:
        document.close()


# ---------------------------------------------------------------- the TyDi halves ---


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    passage: str
    minimal_answer: str
    split: str


SELECTION_COLUMNS: Final = ("language", "document_url", "annotations")
FULL_COLUMNS: Final = (
    "language",
    "document_url",
    "document_plaintext",
    "question_text",
    "passage_answer_candidates",
    "annotations",
)
"""What each TyDi pass reads. Selection needs three columns; only the shortlist needs the
article text, which is the column that makes these shards gigabytes."""


def tydi_articles(
    language: str, *, count: int, exclude_urls: frozenset[str] = frozenset()
) -> tuple[list[tuple[str, str, list[Question]]], str, collections.Counter[str]]:
    """The `count` long articles carrying the most answerable questions, with those questions.

    `exclude_urls` removes articles by `document_url` before ranking is applied — used by the
    confirmatory corpus to guarantee it shares no document with `books-v1`, without disturbing
    the ranking or selection logic that chose `books-v1`'s own 25 articles per language.

    **Two streaming passes, and neither ever holds a shard.** The parquet runs to gigabytes,
    almost all of it other languages' article text, so the first pass counts each article's
    answerable questions over three columns and the second keeps the full rows of the
    shortlisted articles alone. Both read in Arrow batches and filter *in Arrow* before
    anything becomes a Python object: one row group of `document_plaintext` is gigabytes of
    dicts, which is how a build gets killed on a machine with a couple of gigabytes free.

    The shortlist is matched by article URL rather than by row position, which is what lets
    both passes stream — there are no row-group indices to carry between them.
    """
    import pyarrow as pa
    import pyarrow.compute as pc
    from huggingface_hub import HfFileSystem

    revision = _commit(TYDI_DATASET)
    filesystem = HfFileSystem()
    paths = _parquet(filesystem, TYDI_DATASET, revision, "primary_task/")
    name = TYDI_LANGUAGES[language]

    per_article: collections.Counter[str] = collections.Counter()
    for path in paths:
        for batch in _batches(filesystem, path, SELECTION_COLUMNS):
            spoken = batch.filter(pc.equal(batch.column("language"), name))
            for row in spoken.to_pylist():
                if majority_passage(row["annotations"]["passage_answer_candidate_index"]) is None:
                    continue
                per_article[row["document_url"]] += 1

    ranked = [url for url, _ in per_article.most_common() if url not in exclude_urls]
    # Four times the articles needed, because the length floor is only checkable on full rows.
    # Typed `string` rather than inferred: an empty `ranked` — every article excluded, or a
    # language whose questions all lacked agreement — would otherwise make a null-typed
    # array, and `is_in` refuses a value set whose type does not match the column.
    shortlist = pa.array(sorted(set(ranked[: count * 4])), type=pa.string())

    rows_by_article: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for path in paths:
        split = "validation" if "validation" in path else "train"
        for batch in _batches(filesystem, path, FULL_COLUMNS):
            keep = pc.and_(
                pc.equal(batch.column("language"), name),
                pc.is_in(batch.column("document_url"), value_set=shortlist),
            )
            for row in batch.filter(keep).to_pylist():
                row["split"] = split
                rows_by_article[row["document_url"]].append(row)

    dropped: collections.Counter[str] = collections.Counter()
    chosen: list[tuple[str, str, list[Question]]] = []
    for url in ranked:
        if len(chosen) == count:
            break
        rows = rows_by_article.get(url, [])
        if (
            not rows
            or len(max((r["document_plaintext"] for r in rows), key=len))
            < MINIMUM_ARTICLE_CHARACTERS
        ):
            continue
        questions: dict[str, Question] = {}
        for row in rows:
            index = majority_passage(row["annotations"]["passage_answer_candidate_index"])
            if index is None:
                continue
            candidates = row["passage_answer_candidates"]
            minimal = next(
                (
                    passage_text(row["document_plaintext"], start, end)
                    for start, end in zip(
                        row["annotations"]["minimal_answers_start_byte"],
                        row["annotations"]["minimal_answers_end_byte"],
                        strict=True,
                    )
                    if start >= 0
                ),
                "",
            )
            text = " ".join(row["question_text"].split())
            if text in questions:
                dropped["duplicate_question"] += 1
                continue
            questions[text] = Question(
                text=text,
                passage=passage_text(
                    row["document_plaintext"],
                    candidates["plaintext_start_byte"][index],
                    candidates["plaintext_end_byte"][index],
                ),
                minimal_answer=minimal,
                split=row["split"],
            )
        title = unquote(url.rsplit("/wiki/", 1)[1]).replace("_", " ")
        chosen.append((title, url, list(questions.values())))
    return chosen, revision, dropped


async def _revision(client: Any, host: str, title: str, passages: Sequence[str]) -> dict[str, Any]:
    """The revision whose text holds TyDi's passages best, among `SNAPSHOT_CANDIDATES`."""
    from lxml import html as lxml_html
    from lxml.html import HtmlElement

    wanted = [word_keys(text) for text in passages]
    best: dict[str, Any] | None = None
    best_score = -1.0
    for date in SNAPSHOT_CANDIDATES:
        meta = (
            await client.get(
                f"https://{host}/w/api.php",
                params={
                    "action": "query",
                    "prop": "revisions",
                    "titles": title,
                    "rvlimit": 1,
                    "rvstart": f"{date}T00:00:00Z",
                    "rvdir": "older",
                    "rvprop": "ids|timestamp",
                    "format": "json",
                    "formatversion": 2,
                    "redirects": 1,
                },
            )
        ).json()
        page = meta["query"]["pages"][0]
        if "revisions" not in page:
            continue
        revision = page["revisions"][0]
        parsed = (
            await client.get(
                f"https://{host}/w/api.php",
                params={
                    "action": "parse",
                    "oldid": revision["revid"],
                    "prop": "text",
                    "format": "json",
                    "formatversion": 2,
                },
            )
        ).json()
        if "parse" not in parsed:
            # The API answered an error for this revision rather than its text — a deleted or
            # unparseable `oldid`, or a throttle. It is one candidate of four and the others
            # still stand; a build of fifty articles must not end because one revision of one
            # of them could not be rendered.
            continue
        article = collections.Counter(
            word_keys(
                cast("HtmlElement", lxml_html.fromstring(parsed["parse"]["text"])).text_content()
            )
        )
        score = sum(coverage(keys, article) for keys in wanted) / max(1, len(wanted))
        if score > best_score:
            best, best_score = {**revision, "title": page["title"], "match": round(score, 4)}, score
    if best is None:
        raise LookupError(f"{title}: no revision before {SNAPSHOT_CANDIDATES[-1]}")
    return best


async def _print(browser: Any, host: str, revid: int, target: Path) -> None:
    """One revision, printed to A4 exactly as Wikipedia's print stylesheet lays it out.

    Only the old-revision banner and site notice are hidden: they are the viewer's chrome,
    not the article, and every page of a real book has no equivalent.
    """
    tab = await browser.new_page(extra_http_headers={"User-Agent": AGENT})
    try:
        await tab.goto(
            f"https://{host}/w/index.php?oldid={revid}", wait_until="networkidle", timeout=240_000
        )
        await tab.add_style_tag(
            content=(
                "#contentSub, #mw-revision-info, .mw-revision, #siteNotice, .mw-indicators "
                "{ display:none !important; }"
            )
        )
        await tab.pdf(path=str(target), format="A4", print_background=True)
    finally:
        await tab.close()


def _page_keys(path: Path) -> list[collections.Counter[str]]:
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(str(path))
    try:
        return [
            collections.Counter(word_keys(document[i].get_textpage().get_text_range()))
            for i in range(len(document))
        ]
    finally:
        document.close()


def _selection(
    language: str, *, count: int, exclude_urls: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The chosen articles and their questions, in a form that can be kept on disk.

    Kept because it is the expensive half: two streaming passes over shards that run to
    gigabytes, for an answer that does not change between attempts.
    """
    chosen, revision, dropped = tydi_articles(language, count=count, exclude_urls=exclude_urls)
    return {
        "revision": revision,
        "dropped": dict(dropped),
        "articles": [
            {"title": title, "url": url, "questions": [asdict(q) for q in questions]}
            for title, url, questions in chosen
        ],
    }


async def _article(
    client: Any, browser: Any, language: str, pdfs: Path, article: dict[str, Any], *, host: str
) -> dict[str, Any]:
    """One article: the revision matching TyDi's text, printed, with its questions placed."""
    questions = [Question(**entry) for entry in article["questions"]]
    chosen = await _revision(client, host, article["title"], [q.passage for q in questions])
    document_id = f"wiki-{language}-{chosen['revid']}"
    target = pdfs / f"{document_id}.pdf"
    if not target.exists():
        # A file here is *this revision's* print — the name carries the revision id — so
        # reprinting it would spend the same minute for the same bytes.
        await _print(browser, host, chosen["revid"], target)
    pages = _page_keys(target)
    dropped: collections.Counter[str] = collections.Counter()
    kept: list[Query] = []
    for question in questions:
        placed = locate(question.passage, pages)
        if placed is None:
            dropped["passage_not_located"] += 1
            continue
        span = pages[placed.first : placed.last + 1]
        answer = word_keys(question.minimal_answer)
        if answer and max(coverage(answer, page) for page in span) < 0.5:
            dropped["minimal_answer_not_on_located_pages"] += 1
            continue
        kept.append(
            Query(
                id=query_id(f"tydi-{language}", question.text),
                language=language,
                text=question.text,
                evidence=("text",),
                relevant=tuple(
                    Relevant(document=document_id, page=page + 1)
                    for page in range(placed.first, placed.last + 1)
                ),
                source={
                    "dataset": TYDI_DATASET,
                    "split": question.split,
                    "located": {
                        "head": round(placed.head, 3),
                        "tail": None if placed.tail is None else round(placed.tail, 3),
                    },
                },
            )
        )
    document = Document(
        id=document_id,
        language=language,
        title=chosen["title"],
        kind="encyclopedia",
        pages=len(pages),
        pdf=f"{PDF_DIRECTORY}/{target.name}",
        sha256=sha256_of(target),
        licence="CC BY-SA 4.0 (Wikipedia text); questions Apache-2.0 (TyDi QA)",
        source={
            "wikipedia": {
                "title": chosen["title"],
                "revid": chosen["revid"],
                "timestamp": chosen["timestamp"],
                "match": chosen["match"],
            },
            "tydi_url": article["url"],
            "browser": browser.version,
        },
    )
    sys.stdout.write(
        f"{article['title']}: rev {chosen['revid']} ({chosen['timestamp'][:10]}, "
        f"match {chosen['match']}), {len(pages)} pages, {len(kept)}/{len(questions)} questions\n"
    )
    return {
        "documents": [asdict(document)],
        "queries": [asdict(query) for query in kept],
        "dropped": dict(dropped),
    }


async def build_wikipedia(
    language: str,
    pdfs: Path,
    *,
    count: int,
    channel: str,
    exclude_urls: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """One language's Wikipedia half, banked article by article.

    **Per article, not per language.** Printing twenty-five articles takes the better part of an
    hour, and on a machine that is short of memory the process will be taken out somewhere in
    the middle — a stage that kept nothing until its last article would never reach it. Each
    finished article is its own part, so every attempt makes progress that the next one keeps.
    """
    import httpx
    from playwright.async_api import async_playwright

    destination = pdfs.parent
    selection = _cached(
        destination / f"part-tydi-{language}-selection.json",
        partial(_selection, language, count=count, exclude_urls=exclude_urls),
    )
    host = f"{language}.wikipedia.org"
    documents: list[dict[str, Any]] = []
    queries: list[dict[str, Any]] = []
    dropped: collections.Counter[str] = collections.Counter(selection["dropped"])
    async with (
        httpx.AsyncClient(headers={"User-Agent": AGENT}, timeout=180) as client,
        async_playwright() as driver,
    ):
        browser = await driver.chromium.launch(channel=channel or None, headless=True)
        try:
            for index, article in enumerate(selection["articles"]):
                path = destination / f"part-tydi-{language}-{index:02d}.json"
                if path.exists():
                    part = json.loads(path.read_text(encoding="utf-8"))
                else:
                    try:
                        part = await _article(client, browser, language, pdfs, article, host=host)
                    except LookupError:
                        # No revision of this article could be established: every candidate
                        # date answered with an error rather than with text. That is recorded
                        # attrition for one article, not a reason to end a build and throw away
                        # the twenty-four that worked. No part is written, so a later run
                        # retries it — the cause is usually a throttle rather than the article.
                        dropped["revision_unavailable"] += 1
                        sys.stdout.write(f"{article['title']}: no usable revision; skipped\n")
                        continue
                    path.write_text(
                        json.dumps(part, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
                    )
                documents += part["documents"]
                queries += part["queries"]
                dropped.update(part["dropped"])
        finally:
            await browser.close()
    return {
        "documents": documents,
        "queries": queries,
        "provenance": {
            "dataset": TYDI_DATASET,
            "revision": selection["revision"],
            "dropped": dict(dropped),
        },
    }


def _run_wikipedia(
    language: str,
    pdfs: Path,
    *,
    count: int,
    channel: str,
    exclude_urls: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """`build_wikipedia` as a stage: one event loop per language, closed before the next."""
    return asyncio.run(
        build_wikipedia(language, pdfs, count=count, channel=channel, exclude_urls=exclude_urls)
    )


# ------------------------------------------------------------------------ the run ---


def _cached(path: Path, produce: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One unit of work, computed once and then kept on disk.

    **A build this long has to be able to resume, or on a busy machine it never finishes.** A
    unit reads gigabytes of parquet or drives a browser, and a process that is taken out
    part-way must not throw away what it had finished. Everything kept is written in the
    manifest's own shape, so assembling the parts re-derives nothing.
    """
    if path.exists():
        kept: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return kept
    value = produce()
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return value


def _stage(destination: Path, name: str, produce: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One stage of the corpus — a ViDoRe subset, or a language's Wikipedia half."""
    part = _cached(destination / f"part-{name}.json", produce)
    sys.stdout.write(
        f"{name}: {len(part['documents'])} documents, {len(part['queries'])} queries\n"
    )
    return part


def _vidore_part(subset: str, doc_ids: Sequence[str], pdfs: Path) -> dict[str, Any]:
    documents, queries, provenance = build_vidore(subset, doc_ids, pdfs)
    return {
        "documents": [asdict(document) for document in documents],
        "queries": [asdict(query) for query in queries],
        "provenance": provenance,
    }


def build(
    destination: Path,
    *,
    languages: Sequence[str],
    channel: str,
    vidore_documents: Sequence[VidoreDocument] = VIDORE_DOCUMENTS,
    wikipedia_count: int = WIKIPEDIA_ARTICLES,
    exclude_urls: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    pdfs = destination / PDF_DIRECTORY
    pdfs.mkdir(parents=True, exist_ok=True)

    subsets: dict[str, list[str]] = collections.defaultdict(list)
    for item in vidore_documents:
        subsets[item.subset].append(item.doc_id)

    parts: dict[str, dict[str, Any]] = {}
    for subset, doc_ids in subsets.items():
        parts[f"vidore-{subset}"] = _stage(
            destination,
            f"vidore-{subset}",
            partial(_vidore_part, subset, doc_ids, pdfs),
        )
    for language in languages:
        parts[f"tydi-{language}"] = _stage(
            destination,
            f"tydi-{language}",
            partial(
                _run_wikipedia,
                language,
                pdfs,
                count=wikipedia_count,
                channel=channel,
                exclude_urls=exclude_urls,
            ),
        )

    documents = [document for part in parts.values() for document in part["documents"]]
    queries = [query for part in parts.values() for query in part["queries"]]
    manifest = {
        "name": destination.name,
        "built": datetime.now(UTC).isoformat(timespec="seconds"),
        "fingerprint": fingerprint(documents, queries),
        "provenance": {name: part["provenance"] for name, part in parts.items()},
        "documents": documents,
        "queries": queries,
    }
    (destination / MANIFEST_FILE).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build §33.1 item 5's evaluation corpus.")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--wikipedia",
        default="ar,en",
        help="TyDi languages to render from Wikipedia. `en` is the control that separates a "
        "language effect from a source effect.",
    )
    parser.add_argument(
        "--browser-channel",
        default="chrome",
        help="Playwright channel for printing; empty for Playwright's own Chromium.",
    )
    parser.add_argument(
        "--vidore-documents",
        choices=("v1", "confirmatory"),
        default="v1",
        help="Which fixed English document list to render — 'confirmatory' is the §33.1 item 5 "
        "confirmatory-run list, disjoint from 'v1' (books-v1) by doc_id.",
    )
    parser.add_argument(
        "--wikipedia-count",
        type=int,
        default=WIKIPEDIA_ARTICLES,
        help="How many Wikipedia articles to select per language.",
    )
    parser.add_argument(
        "--exclude-manifest",
        type=Path,
        default=None,
        help="An existing corpus manifest.json whose TyDi article URLs must not recur here — "
        "what guarantees the confirmatory corpus shares no document with books-v1.",
    )
    arguments = parser.parse_args(argv)
    languages = [code for code in arguments.wikipedia.split(",") if code]
    vidore_documents = (
        VIDORE_DOCUMENTS_CONFIRMATORY
        if arguments.vidore_documents == "confirmatory"
        else VIDORE_DOCUMENTS
    )
    exclude_urls: frozenset[str] = frozenset()
    if arguments.exclude_manifest is not None:
        excluded_manifest = json.loads(arguments.exclude_manifest.read_text(encoding="utf-8"))
        exclude_urls = frozenset(
            entry["source"]["tydi_url"]
            for entry in excluded_manifest["documents"]
            if "tydi_url" in entry.get("source", {})
        )
    try:
        manifest = build(
            arguments.out,
            languages=languages,
            channel=arguments.browser_channel,
            vidore_documents=vidore_documents,
            wikipedia_count=arguments.wikipedia_count,
            exclude_urls=exclude_urls,
        )
    except Exception as error:
        sys.stderr.write(f"The corpus could not be built: {type(error).__name__}: {error}\n")
        return EXIT_UNRUNNABLE
    counts = collections.Counter(query["language"] for query in manifest["queries"])
    sys.stdout.write(
        f"\n{len(manifest['documents'])} documents, {dict(counts)} queries, fingerprint "
        f"{manifest['fingerprint']} -> {arguments.out / MANIFEST_FILE}\n"
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
