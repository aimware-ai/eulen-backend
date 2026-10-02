# Arabic OCR corpus sourcing — the e-Marefa / Arcif investigation

**Authority.** This is the record §33.1 item 1's acceptance gate is built on. `eval/ocr/README.md`
records the *measurement* the gate produced; this document records where the corpus it measured
came from and, more importantly, what could **not** lawfully be obtained and why. It does not
make an architecture decision — the engine decision is §10.3.4's and is settled — and it does not
close any `[OPEN]` item.

**Status of the search directive.** The founder authorised replacing the unavailable Jordanian
physical-scan corpus with a rigorously sourced corpus obtained through research of e-Marefa and
Arcif, **provided materials can be lawfully accessed, evaluated and reproduced sufficiently for
credible measurement**. This document reports what that research found, including the case where
the answer is "these materials cannot be reproduced", which is itself a finding the directive
requires be recorded rather than worked around.

---

## 1. Method

Stateless research against primary sources only: the e-Marefa and Arcif official sites, the
Arcif 2025 report, the KITAB-Bench project and its published components, and the Arabic
open-access journal platforms. Every claim below is marked **Observed** (sourced and cited) or
**Inference** (this document's own reasoning). Where a source could not be reached or a licence
could not be established, that is stated as a gap rather than filled in.

---

## 2. Finding 1 — Arcif is e-Marefa's own citation index, and a *ranking*, not a content API

**Observed.** The Arab Citation & Impact Factor, "Arcif", is published from `emarefa.net/arcif/`
— it is an e-Marefa product, not an independent third party. Its own description: *"a
comprehensive database providing citations of peer reviewed academic journals in the Arab world …
linking the output and volume of citations to hundreds of thousands of articles published in
Arabic…"* ([Arcif](https://emarefa.net/arcif/)).

**Observed.** Arcif publishes an annual report. The 2025 edition covers **1,272 Arabic peer-
reviewed journals** (2024: 1,201; 2023: 1,155; 2021: 877), across 19 Arab states and 59
disciplines, drawn from 1,081 universities, research centres and scientific societies
([Arcif facts](https://emarefa.net/arcif/); [2025 report](https://emarefa.net/arcif/2025-report/)).
The report is distributed as a downloadable PDF: `https://emarefa.net/arcif/wp-content/uploads/2025/12/ARCIF-2025.pdf`.

**Inference, and the load-bearing one.** What Arcif provides is a *selection frame*: which Arabic
academic journals are canonical, which disciplines they cover, and who publishes in them. It is
not a content store — the report is results and indicators, and the citation records are accessed
through e-Marefa. So Arcif is the right authority for **which** Arabic academic journals a
representative corpus should be built from; it is not a source of documents.

## 3. Finding 2 — e-Marefa's full text is subscription-only and cannot be reproduced

**Observed.** e-Marefa is *"one of the largest global databases interested in the Arab content and
information industry"*, holding **around 7,000,000 records** — journals, articles, theses,
e-books, reports, conference proceedings — covering all Arab countries and disciplines
([e-Marefa](https://emarefa.net/); [Why Marefa](https://emarefa.net/why-marefa/)).

**Observed.** Access is by institutional subscription. e-Marefa sells "academic packages" and
"governmental solutions" to libraries, universities and ministries
([Academic Packages](https://emarefa.net/academic-packages/);
[Governmental Solutions](https://emarefa.net/governmental-solutions/)). No self-service
programmatic access route — API, OAI-PMH endpoint, or bulk export — was found, and none is
advertised anywhere on the offered surfaces.

**Observed, and already on file in this repository.** The earlier source-landscape research
reached the same conclusion and recorded it as a gap rather than an assumption: *"e-Marefa …
Confirmed to exist and be substantial (~7M records, ~400K full-text Arabic articles), but it is
an institutional-subscription database product (comparable to EBSCO), not a public API — no
self-service programmatic access route was found."* (`doc/ACADEMIC_SOURCE_RESEARCH.md` §3.11).

**Conclusion — e-Marefa content is excluded from the corpus.** Two conditions the directive set
are not met: the materials cannot be lawfully accessed for this purpose without a subscription
that carries no harvesting or redistribution right, and they cannot be **reproduced** into a
corpus a third party could rebuild. Admitting subscription text into a measurement set would put
member-only content into a derived artefact and would make the measurement non-reproducible by
anyone without the same subscription. **Nothing in `eval/ocr/` is drawn from e-Marefa.** This is
the honest outcome the directive anticipated: *"Never fabricate inaccessible samples or
evidence."*

## 4. Finding 3 — the lawfully accessible Arabic academic material that fills the frame

**Observed.** Two categories of Arabic academic content *are* lawfully accessible, reproducible
and redistributable, and the corpus is built from them:

1. **KITAB-Bench** (ACL 2025; `mbzuai-oryx/KITAB-Bench`, Apache-2.0 tooling, components under
   their own licences), published as `ahmedheakl/arocrbench_*` on Hugging Face. Its collections
   are Arabic books, historical print, tables, handwriting and document understanding — the
   Arabic academic material, decomposed into measurable domains
   ([KITAB-Bench](https://github.com/mbzuai-oryx/KITAB-Bench); [arXiv 2502.14949](https://arxiv.org/abs/2502.14949)).
   Its `hindawi` component's upstream is CC-BY.
2. **Open-access Arabic journal platforms** — in particular the Algerian Scientific Journal
   Platform (CERIST, `asjp.cerist.dz`), which hosts and indexes Algeria's national academic
   journals under OJS, many of them Arcif-accredited ([ASJP](https://asjp.cerist.dz/)).

**Inference.** The KITAB-Bench components are the lawfully reproducible material that *maps onto*
the Arcif disciplines — history (`historyar`), general Arabic print (`arabicocr`), the book and
tables collections — and they are the same assets §33.1 item 1 names by name as the acceptance
gate's foundation. The corpus therefore stays inside the assets the architecture already
sanctioned and extends them, rather than introducing a new legal surface.

**Observed, and recorded because it was tried.** `arocrbench_adab` — a literary collection — was
added as a bucket and then removed: its rows are line crops shorter than the corpus's minimum
truth length, so it filled **zero** cases rather than a thin one. A bucket that can never fill is
dead weight, so it was dropped and replaced with the history collection, which fills.

**Gap, stated rather than papered over.** A bucket built directly from ASJP journal PDFs would
require per-journal licence clearance (ASJP hosts several licence regimes, some non-commercial)
and a fetch mechanism robust to URLs that move. It is a candidate for a later corpus revision,
not implemented here, because the licence-per-article work cannot be completed to a defensible
standard inside this pass.

---

## 5. Contamination control

**The risk.** A closed hosted service may have trained on public Arabic OCR benchmarks. If it
did, a high score on KITAB-Bench-derived cases measures memorisation, not recognition. This is
`eval/ocr/README.md`'s limitation 3, and it is the single most important threat to the corpus's
validity.

**What is done about it.**

- **The Arabic/English agreement test is retained as the primary signal.** A model that had seen
  the Arabic handwriting set would score Arabic far *above* its English; the adopted engine sits
  within 0.015 of English across languages, which is evidence against memorisation
  (`eval/ocr/README.md`, finding 2).
- **Every case carries the SHA-256 of the exact pixels it scored.** A published case can be tied
  to its bytes, so a future revision can prove which pages a score was computed over — the
  precondition for any contamination audit.
- **The capture label is provenance, not inference.** Cases declare `native-digital` or `scan`
  from where they came from, so the reproduction-vs-recognition split is not itself a classifier's
  opinion.
- **What cannot be established is named.** No corpus of *unseen* Jordanian academic scans exists,
  so "the engine has never seen this" cannot be proven for the corpus as a whole. The resolution
  path is unchanged: when the scanning operation's own output exists, it is a new bucket and a
  re-run, and the fingerprint changes to say so.

**Inference.** The strongest available anti-contamination move within the lawfully accessible set
is to keep the corpus's composition documented per case (dataset, licence, capture, digest) so
that any future claim about unseen data has a baseline to be measured against. That is what the
builder emits.

---

## 6. The corpus this produces

`tools/ocr_corpus.py` assembles it; `eval/ocr/README.md` records its structure and its measured
results. The buckets, their provenance and their capture label:

| bucket | n | dataset | licence | capture |
|---|---|---|---|---|
| `ar-digital` | 12 | `ahmedheakl/arocrbench_hindawi` | KITAB-Bench (ACL 2025); Hindawi CC-BY upstream | `native-digital` |
| `ar-scanned` | 10 | `ahmedheakl/arocrbench_historicalbooks` | KITAB-Bench (ACL 2025) | `scan` |
| `ar-print` | 12 | `ahmedheakl/arocrbench_arabicocr` | KITAB-Bench (ACL 2025) | `scan` |
| `ar-history` | 10 | `ahmedheakl/arocrbench_historyar` | KITAB-Bench (ACL 2025) | `scan` |
| `ar-tables` | 10 | `ahmedheakl/arocrbench_tables` | KITAB-Bench (ACL 2025) | `native-digital` |
| `ar-handwritten` | 16 | `ahmedheakl/arocrbench_khatt` | MIT | `scan` |
| `ar-handwritten-paragraph` | 12 | `ahmedheakl/arocrbench_khattparagraph` | KITAB-Bench (ACL 2025) | `scan` |
| `en-typeset` | 12 | `getomni-ai/ocr-benchmark` | public | `scan` |
| `en-tables` | 10 | `getomni-ai/ocr-benchmark` | public | `scan` |
| `en-handwritten` | 16 | `Teklia/IAM-line` | research use | `scan` |

Counts are the requested target; a bucket that cannot fill records the shortfall in the set's
provenance rather than padding from elsewhere (`tools/ocr_corpus.py`) — `ar-scanned` asks for 12
and fills 10, and the shortfall is visible in `cases.json` rather than hidden by a smaller `n`.

**Nothing downloaded is committed.** Each source carries its own licence; `.gitignore` excludes
`*/pages/` and `*/cases.json`, and what is committed is the builder and the report. A set is
rebuilt with:

```
uv run --group bakeoff                python -m tools.ocr_corpus  --out eval/ocr/acceptance-v1
uv run --group ingest --group bakeoff python -m tools.ocr_bakeoff --set eval/ocr/acceptance-v1 --out eval/ocr/acceptance-v1/report.json
```

---

## 7. Capture taxonomy

Every case declares one of two captures, and the report never averages across them (§10.3.2):

- **`native-digital`** — the page exists as a digital document: a rendered PDF page, an exported
  slide, a text-layer page rasterised for scoring. No capture artefacts by construction. This is
  a test of *reproduction*.
- **`scan`** — the page was scanned or photographed from paper: KITAB-Bench's historical books and
  Arabic print, the KHATT handwriting scans, the English document benchmark's photographed pages.
  It carries a scanner's or a phone camera's artefacts. This is a test of *recognition*, which is
  the capability §7.6 sells when it accepts a photographed page.

The label is **provenance, not a guess from pixels**: a bucket's capture is set by where its rows
came from and travels into `cases.json` with the case. Where one source mixes the two (the English
document benchmark publishes digital pages and phone captures under one label), the bucket takes
the harder label and its `note` says so.

---

## 8. Reproducibility

- The builder: `tools/ocr_corpus.py`; the acceptance run: `tools/ocr_bakeoff.py`; the
  capture-quality experiment: `tools/ocr_capture_quality.py`.
- The measured acceptance report: `eval/ocr/acceptance-v1/report.json`, carrying the case-set
  fingerprint and a 95% bootstrap interval beside every mean.
- The measured capture curves: `eval/ocr/capture-quality-v1/report.json`, from which
  `eulen/knowledge/ingestion/capture.py` reads its thresholds.
- The case-set provenance (`cases.json`) records each bucket's dataset, licence, requested and
  taken counts, capture, and this document's path.

---

## 9. What this document does not do

- It does not claim the corpus is free of contamination; it records the evidence for and against,
  and the resolution path (a real Jordanian scan bucket when it exists).
- It does not make e-Marefa or Arcif dependencies, or fetch anything from them.
- It does not close §33.2 item 3 (Arabic-specialist index access), which remains **narrowed, not
  closed**, as that register records.
- It does not add a hard capture gate to the student upload path. The standard in
  `capture.py` is measured and enforceable; where it is applied operationally is a founder
  decision (§33.1 item 1 puts capture quality in the scanning operation), recorded in
  `OPERATIONS.md` §7.

**Sources.**
[Arcif](https://emarefa.net/arcif/) ·
[Arcif 2025 report](https://emarefa.net/arcif/2025-report/) ·
[ARCIF-2025.pdf](https://emarefa.net/arcif/wp-content/uploads/2025/12/ARCIF-2025.pdf) ·
[e-Marefa](https://emarefa.net/) ·
[e-Marefa academic packages](https://emarefa.net/academic-packages/) ·
[e-Marefa governmental solutions](https://emarefa.net/governmental-solutions/) ·
[Algerian Scientific Journal Platform](https://asjp.cerist.dz/) ·
[KITAB-Bench](https://github.com/mbzuai-oryx/KITAB-Bench) ·
[KITAB-Bench paper](https://arxiv.org/abs/2502.14949) ·
`doc/ACADEMIC_SOURCE_RESEARCH.md` §3.11
