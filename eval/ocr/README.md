# The Arabic OCR / parsing acceptance set (§10.3.4, §33.1 item 1)

This directory holds the case sets `tools/ocr_bakeoff.py` scores. Build one and run it with:

```
uv run --group bakeoff                python -m tools.ocr_corpus  --out eval/ocr/acceptance-v1
uv run --group ingest --group bakeoff python -m tools.ocr_bakeoff --set eval/ocr/acceptance-v1 --out eval/ocr/acceptance-v1/report.json
```

Both groups, because a bake-off scores the losers too: `ingest` carries the adopted engine and
`bakeoff` carries the four it beat. `--engine azure-document-intelligence` alone needs only
`ingest`, plus `INGESTION_OCR_ENDPOINT` and `INGESTION_OCR_API_KEY`.

## The decision this directory records

```
INGESTION_OCR_ENGINE=azure-document-intelligence
INGESTION_OCR_HANDWRITING_ACCEPTED=true
```

**Azure AI Document Intelligence, `prebuilt-layout`, API version `2024-11-30`.** Five engines
were scored on the original `acceptance-v1` — 86 cases, both languages, all three modalities,
report fingerprint `32c80874da5d`. **The set has since been extended to 120 cases** across ten
buckets, every case labelled `native-digital` or `scan`, and the adopted engine re-scored over
it (fingerprint `145f3790a858`); that run is now in `acceptance-v1/report.json` and is the one to
quote. Text fidelity is `1 - normalised character edit distance`; reading order is LCS over token
streams; table is cell recall.

| | `rapidocr` | `easyocr` | `paddleocr` | `paddleocr-vl` | **`azure-document-intelligence`** |
|---|---|---|---|---|---|
| ar typeset — fidelity | 0.000 | 0.485 | 0.722 | 0.884 | **0.931** |
| ar typeset — order | 0.000 | 0.235 | 0.381 | 0.708 | **0.752** |
| ar handwritten — fidelity | 0.000 | 0.300 | 0.386 | 0.680 | **0.793** |
| ar table — cells | 0.000 | 0.252 | 0.491 | 0.701 | **0.779** |
| en typeset — fidelity | 0.494 | 0.463 | 0.477 | **0.619** | 0.533 |
| en handwritten — fidelity | 0.653 | 0.295 | 0.774 | **0.968** | 0.808 |
| en table — cells | 0.867 | 0.560 | 0.902 | 0.848 | **0.965** |
| **handwriting bar** (floor 0.75) | 0.000 | 0.295 | 0.386 | 0.680 | **0.793 ✓** |
| cases failed | 48 / 86 | 0 / 86 | 0 / 86 | 1 / 86 | 1 / 86 |
| seconds/page | 1.92 | 12.70 | 27.36 | 12.16 | 8.66 |
| cost/page | — | — | — | $0.00011 | — |
| rectangles (§10.4) | yes | yes | yes | **no** | **yes** |

### The acceptance re-run — 120 cases, capture-labelled (2026-09-30)

The corpus was extended to ten buckets (below) and **every case labelled by capture** —
`native-digital` or `scan` — so a page read from a text layer is never averaged into one read
from paper (§10.3.2). The adopted engine was re-scored over all **120 cases: 0 failures,
4.98 s/page**:

| language | modality | text fidelity | 95% interval | n |
|---|---|---|---|---|
| ar | typeset | 0.929 | [0.905, 0.951] | 44 |
| ar | handwritten | 0.848 | [0.785, 0.897] | 28 |
| ar | table (cells) | 0.695 | [0.607, 0.784] | 10 |
| en | typeset | 0.582 | [0.520, 0.647] | 12 |
| en | handwritten | 0.808 | [0.667, 0.938] | 16 |
| en | table (cells) | 0.549 | [0.415, 0.664] | 10 |

**The handwriting bar is 0.808** — the *worse* of ar 0.848 and en 0.808, because §22.1 makes the
languages equal — and it clears the 0.75 floor.

**The capture split, which is why the label exists.** Capture on its own is confounded by
modality: the born-digital cases are typeset and table pages while the scans include handwriting,
so the report crosses capture with modality. Arabic typeset exists under **both** captures:

| capture | ar typeset fidelity | 95% interval | n |
|---|---|---|---|
| `native-digital` | **0.972** | [0.960, 0.981] | 12 |
| `scan` | **0.913** | [0.882, 0.941] | 32 |

**The intervals do not overlap.** Recognising a genuine scan of an Arabic academic page costs
about **6 fidelity points** against reproducing a born-digital one, and that gap *is* the
capability §7.6 sells when it accepts a photographed page — the number §33.1 item 1's capture
standard exists to protect, and the reason a mean over both would have been the wrong headline.

**Statistics.** Every cell carries its `n` and a seeded 2,000-resample percentile bootstrap
interval (`bakeoff.bootstrap_interval`), so a difference can be read against its sampling error
rather than against zero. The original run's one failure was an oversized phone photograph; the
extended set's English pages do not include it.

**Where the corpus came from, and what could not be used**, is
`ARABIC_OCR_CORPUS_SOURCING.md`: e-Marefa's subscription text is excluded as impossible to
reproduce lawfully, and Arcif frames the Arabic journals and disciplines the buckets represent.

Four findings decided it, and only the first is a ranking.

**1. It is the first engine ever to clear §7.6's handwriting bar.** The bar is the *worse* of
the two languages against a 0.75 floor, because §22.1 makes Arabic and English equal. Fourteen
engines have now been scored across five rounds and the other thirteen all failed it: the best
bar any of them reached was `paddleocr-vl`'s 0.680, and the previous default measured 0.386.
§7.6 has accepted handwritten notes from day one and their recognition has never been claimed.
It is claimed now, and the claim is a number.

**2. The two languages agree, which is what separates capability from memorisation.** Arabic
handwriting 0.793 against English handwriting 0.808 — 0.015 apart. Two other candidates scored
Arabic handwriting *far above* their English, which is the signature of a model that has seen
`arocrbench_khatt` rather than one that reads Arabic: `sherif1313/Arabic-handwritten-OCR-4bit`
reads Arabic handwriting at 0.803 and English at 0.541, and `Katib-0.8B` 0.664 against 0.735
with tashkeel injected that §10.12's substring verification would reject. Neither is
adoptable on a number that cannot be trusted to transfer.

**3. Accuracy did not decide it on its own, and never has.** The runner-up on Arabic —
`paddleocr-vl`, the engine that led round one and still beats the winner on both English
buckets — returns text with no detections, and §10.4 makes `(document_id, page, bbox)` the
addressing primitive that `EULEN_UX_BLUEPRINT.md` §6.2's "exactly where the claim came from"
depends on. So round three made **spatial grounding a
first-class measure**: every rectangle is checked for well-formedness, and a sample of them is
cropped out of the page and read back by an independent engine to see whether the text inside
matches what the box claimed. The adopted engine has the best grounding in the programme —
98.8% of boxes well-formed, 69.9% mean localisation agreement, 75.4% *well-grounded* — and
`eulen/knowledge/ingestion/bakeoff.py` carries those measures, with
`tests/eulen/knowledge/ingestion/test_grounding.py` behind the primitives and
`test_bakeoff.py` behind their place in the report.

**Grounding is part of the harness's report rather than a side measurement**, and it was moved
there deliberately: an engine with excellent fidelity and unusable rectangles is not a usable
engine, and a report that could not tell the two apart is how one nearly got adopted.
`--reference <engine>` turns it on; a run without one records `grounding: null` and prints
*"geometry not verified in this run"* on its own face, so an unverified run cannot be mistaken
for an engine that scored zero. The reference engine's own geometry is never scored — an engine
confirming its own rectangles measures its consistency, not their correctness — so its
grounding block is absent rather than flattering.

The figures above were measured by that verification pass. The committed `report.json`
predates the flag and carries no grounding block at all — it was produced before the measure
was wired into the report — so it records the three accuracy measures and nothing about
geometry. Re-running it with `--reference paddleocr` is what fills the per-engine blocks in,
and it costs one recognition per rectangle: several hours against these five engines, which is
why verification is a deliberate run rather than the default.

**4. It is a second vendor and a per-page invoice, entered deliberately.** Every other engine
scored either runs on hardware Eulen already pays for or bills through `INFERENCE_BASE_URL`.
`prebuilt-layout` is $10 per 1,000 pages on S0. That is the largest single line §18.9 Group C
was always going to carry, and `BatchReport.ocr_pages` is the quantity it is reconstructed
from — which is also why §10.3.2's born-digital branch stopped being an optimisation and
became a cost control: every page it keeps on the born-digital side is money.

### The wider programme — thirteen engines that did not win

Rounds two to five went well past the four engines of round one, on the same 86 cases and the
same measures. The bar column is the handwriting bar as §10.3.4 defines it — the worse of the
two languages — against the 0.75 floor.

| engine | ar typeset | ar handwriting | bar | ar table | box validity | localisation | why not |
|---|---|---|---|---|---|---|---|
| **`azure-document-intelligence`** | **0.931** | **0.793** | **0.793 ✓** | **0.779** | 0.988 | **0.699** | **adopted** |
| `surya-ocr-2` | 0.858 | 0.504 | 0.504 | 0.759 | **1.000** | 0.616 | OpenRAIL-M weights — §28 commercial blocker |
| `qwen3-vl` | 0.703 | 0.493 | 0.493 | 0.707 | 0.296 | 0.279 | 70% of its boxes are unusable |
| `katib-0.8b` | 0.670 | 0.664 | 0.664 | 0.203 | 0.000 | 0.000 | no geometry; injects tashkeel |
| `sherif-hw-3b` | 0.603 | 0.803 | 0.541 | 0.168 | 0.000 | 0.000 | no geometry; KHATT signature |
| `tesseract` | 0.541 | 0.323 | 0.263 | 0.303 | 0.907 | 0.360 | below every engine above it |
| `deepseek-ocr-2` | 0.454 | 0.052 | 0.052 | 0.548 | 0.966 | 0.223 | emits a training-artifact pangram on all ten Arabic scans |

`HusseinYoussef/Arabic-OCR` (a 2020 line-segmentation research repository, unmaintained),
`Qari-OCR-0.2.2.1` (truncates or loops; mean fidelity 0.083), Transkribus and ScanRead
(handwriting-archive services without a benchmarkable API on the terms available) and
`deepseek-ai/DeepSeek-OCR` were examined in the same rounds and did not reach a comparable
score. `sarapd/Qwen3-ASR-1.7B_Jordanian_Dialect_Arabic` was investigated and is **not an OCR
model at all** — it is speech recognition, and it belongs to §7.6's audio lane rather than this
one.

### DeepSeek's OCR API — measured 2026-12-15, not adopted

The hosted OCR API at the chat provider's own origin (`deepseek-ocr`,
`eulen/knowledge/ingestion/deepseek_ocr.py`) was scored on the 120-case acceptance set, fingerprint
`145f3790a858` — the set Azure's re-run used — in CI run `49639561188`
(`eval/ocr/bakeoff/49639561188/report.json`). Text fidelity:

| engine | ar typeset | ar handwriting | ar table | en typeset | en handwriting | en table | bar |
|---|---|---|---|---|---|---|---|
| `azure-document-intelligence` | **0.929** | **0.848** | **0.695** | **0.582** | 0.808 | **0.550** | **0.808 ✓** |
| `deepseek-ocr` | 0.704 | 0.520 | 0.012 | 0.423 | **0.843** | 0.127 | 0.520 ✗ |

It fails §7.6's handwriting bar on Arabic and trails Azure on every Arabic measure, so Azure stays
the engine. It is cheaper ($0.027 for the 120 pages, against Azure's per-page invoice) and faster
(3.2 s a page against 5.0), and it reads English handwriting slightly better, none of which a
failed bar can outweigh. It stays registered as an engine, uncleared for handwriting
(`runtime.HANDWRITING_CLEARED`). Its Arabic-table fidelity of 0.012 is low enough to be partly a
reading of its output format rather than of the page; the decision does not rest on it.

**Surya is the one exclusion that a score cannot overturn.** It is the strongest open-weight
result here and §28 flags its OpenRAIL-M weights as a commercial blocker; that is a licence
decision, not a measurement.

### Four limitations this decision carries

Stated here rather than left to be discovered:

1. **One case failed.** `en-typeset-007` is a 4032×3024 phone photograph, rejected as larger
   than 4 MB. That is the **F0 free tier's** input cap, not the service's — S0 allows 500 MB —
   but it scores zero, which is why English typeset reads 0.533 rather than the 0.581 the other
   eleven pages average. `paddleocr-vl` failed the same page for the same reason, and the local
   engines only survived it by downscaling to 4000 pixels first. **The extended re-run scores
   0 failures out of 120** — the English pages it draws do not include that photograph, so the
   cap is real but is not currently exercised.
2. **English is its weaker language, and `paddleocr-vl` beats it there.** English typeset
   0.533 against 0.619, English handwriting 0.808 against 0.968 — phone photographs of printed
   pages and IAM lines. Arabic is unaffected and §22.1's equality is satisfied in the direction
   that was at risk, but the runner-up is genuinely better at English and it is not close.

   **There is no mitigation available, which is different from none being needed.** Routing
   English to `paddleocr-vl` would produce English chunks with no rectangle at all, so every
   English citation would lose the highlight §10.4 exists to address — trading a fidelity gap
   for a broken guarantee. Among the engines that *do* return rectangles, the adopted one leads
   **all six** language-by-modality buckets, English included: typeset 0.533 against
   `rapidocr`'s 0.494, handwriting 0.808 against `paddleocr`'s 0.774, tables 0.965 against
   0.902. So the gap is real, it is recorded, and closing it means a better rectangle-producing
   engine rather than a routing policy.
3. **Training-set contamination cannot be ruled out for a closed service.** The
   Arabic-versus-English agreement in finding 2 is strong evidence against it, but it is
   evidence rather than proof, and only unseen Jordanian handwriting settles it. That corpus
   does not exist yet (see below).

   **Classified as residual uncertainty with a defined resolution path, not a blocker.** It
   blocks nothing because the capability it qualifies is already conditional on a *measurement*
   rather than on a vendor claim: `INGESTION_OCR_HANDWRITING_ACCEPTED` is what §7.6's
   handwriting capability rests on, an operator sets it from a report, and a run against the
   Jordanian bucket that contradicts this one turns it off without a line of code changing.
   The engine keeps reading handwriting either way; what would change is whether Eulen says so.
   The corpus is produced by the scanning operation, which plan §0.5 and §10.1.1 put outside
   the critical path by decision — so treating its absence as a gate would be inventing a
   dependency the architecture deliberately removed.
4. **The handwritten/printed style flag over-reports.** The service flagged 54 of 86 pages as
   containing handwriting where 32 actually do, so nothing in Eulen reads it. Handwriting
   remains a declared engine capability set from this gate's outcome (§7.6), never a per-page
   detection.

### A note on the instruction the hosted VLM candidate is given

`candidates.OCR_INSTRUCTION` is scoring apparatus and it had to be measured, not assumed. A
terse `OCR:` was tried first, on the reasoning that a document-parsing model needs no prompt.
On clean born-digital Arabic it held; on the scanned historical bucket the model abandoned
transcription and began describing the page in English prose, emitting 3.5x the page's own
character count and exhausting the request timeout on six pages. Replacing it with an explicit
transcribe-only sentence moved mean scanned-Arabic fidelity from **0.101 to 0.800** and the
length ratio from 3.46 to 0.95. Every published run uses the corrected instruction; the earlier
one is not comparable and is not published.

### A recorded risk, not a disqualification

DeepInfra is visibly consolidating small dedicated OCR checkpoints into general VLMs:
`allenai/olmOCR-7B-0725-FP8` was deprecated into `allenai/olmOCR-2-7B-1025`, which is itself
deprecated as of 2026-05-07 and redirects to `google/gemma-4-31B-it` — a general model, not an
OCR one. `PaddlePaddle/PaddleOCR-VL-0.9B` carries no banner and is live, though the catalogue
API reports the same 2026-05-07 timestamp for every dedicated OCR checkpoint it serves. The
risk is recorded beside the numbers because it bears on any decision to depend on a hosted
checkpoint; it does not apply to the adopted engine, which is a first-party service with a
versioned API rather than a community checkpoint on an aggregator.

## Where the corpus comes from

`tools/ocr_corpus.py` assembles it from public datasets — ten buckets, balanced across both
languages and all three modalities that §33.1 item 1 requires. **The sourcing decision behind
them, including why e-Marefa's subscription text is excluded and how Arcif frames the Arabic
academic journals they represent, is `ARABIC_OCR_CORPUS_SOURCING.md`:**

| bucket | n | dataset | capture | why |
|---|---|---|---|---|
| `ar-digital` | 12 | `ahmedheakl/arocrbench_hindawi` | `native-digital` | clean born-digital MSA typesetting |
| `ar-scanned` | 10 | `ahmedheakl/arocrbench_historicalbooks` | `scan` | degraded print, the book-library case |
| `ar-print` | 12 | `ahmedheakl/arocrbench_arabicocr` | `scan` | Arabic print at region scale, a second collection |
| `ar-history` | 10 | `ahmedheakl/arocrbench_historyar` | `scan` | historical print, Arcif's humanities/history |
| `ar-tables` | 10 | `ahmedheakl/arocrbench_tables` | `native-digital` | real Arabic table cells |
| `ar-handwritten` | 16 | `ahmedheakl/arocrbench_khatt` | `scan` | Arabic handwriting, §7.6's distinct capability |
| `ar-handwritten-paragraph` | 12 | `ahmedheakl/arocrbench_khattparagraph` | `scan` | handwriting at paragraph rather than line scale |
| `en-typeset` | 12 | `getomni-ai/ocr-benchmark` | `scan` | English documents, incl. phone captures |
| `en-tables` | 10 | `getomni-ai/ocr-benchmark` | `scan` | English table cells |
| `en-handwritten` | 16 | `Teklia/IAM-line` | `scan` | English handwriting |

**Every case declares its `capture`** — `native-digital` or `scan` — and the report never
averages across it. The label is provenance, set by the bucket rather than inferred from an
image, and it travels into `cases.json` beside each case's pixel `sha256`.

**Every Arabic bucket is KITAB-Bench**, which is the first asset §33.1 item 1 names —
`arocrbench_*` are its published components (ACL 2025). Two of the four assets it names are
not here, for different reasons:

- **The 20–30 scanned Jordanian textbook pages and ~10 digital Arabic PDFs do not exist yet.**
  They come from the book-scanning operation, which is produced outside engineering and is
  explicitly not on the critical path (plan §0.5, §10.1.1). When they arrive they are a bucket
  and a re-run, and the fingerprint changes to say so. **This is the one outstanding input that
  would settle limitation 3 above**, and it is the reason the gate stays a standing measurement
  rather than a closed decision.
- **Misraj-DocOCR was tried and rejected on inspection**: it contains no pipe tables at all, so
  the Arabic table bucket filled with zero cases and the run simply printed `table=0.000` —
  indistinguishable from an engine that cannot read tables. `arocrbench_tables` publishes real
  cells and replaced it. `tests/tools/test_ocr_corpus.py` holds the check that caught it.

`ar-scanned` asks for 12 and filled 10; a bucket that cannot fill is recorded in the set's
provenance rather than silently padded from elsewhere.

**Nothing downloaded here is committed.** Each source carries its own licence, so `.gitignore`
excludes `*/pages/` and `*/cases.json` — the same posture `eval/gold/README.md` records for
material Eulen did not author. What is committed is the builder that reproduces a set and the
`report.json` a set produced.

## `cases.json`

One JSON document per set, beside the assets it names. Paths are relative to the set's own
directory, so a set is movable and a fingerprint does not change because somebody checked the
assets out somewhere else.

```json
{
  "name": "acceptance-v1",
  "sourcing": "ARABIC_OCR_CORPUS_SOURCING.md",
  "cases": [
    {
      "id": "ar-scanned-004",
      "language": "ar",
      "modality": "typeset",
      "capture": "scan",
      "source": "pages/ar-scanned-004.png",
      "sha256": "<the digest of the PNG's own bytes>",
      "truth": "الميتوكوندريا هي موقع الفسفرة التأكسدية في الخلايا حقيقية النواة."
    },
    {
      "id": "ar-handwritten-002",
      "language": "ar",
      "modality": "handwritten",
      "capture": "scan",
      "source": "pages/ar-handwritten-002.png",
      "sha256": "...",
      "truth": "..."
    },
    {
      "id": "ar-tables-001",
      "language": "ar",
      "modality": "table",
      "capture": "native-digital",
      "source": "pages/ar-tables-001.png",
      "sha256": "...",
      "truth": "...",
      "truth_rows": [["العنصر", "الرمز"], ["هيدروجين", "H"]]
    }
  ]
}
```

`truth` may be omitted **only** for a born-digital, left-to-right PDF, whose own text layer is
the ground truth — `pdfplumber`'s char-level output, which §33.1 item 1 names as the measurement
harness. A scan or a photograph has no text layer, so its truth has to be transcribed; and an
Arabic page's layer does not read back in order (`pdfplumber` returns visual order and
presentation forms, which scored a correct engine 0.073 and a reversed one 0.080), so its truth
is transcribed too (§32.88). `CaseSet.validate` refuses a case that is none of these rather than
silently skipping it.

## What the harness refuses

Four refusals, each closing a way this experiment could report a figure that looks like
evidence and is not:

1. **A case with no ground truth and no text layer.** It cannot be scored at all.
2. **A set with no handwritten cases.** §7.6 accepts handwritten notes from day one and calls
   handwriting OCR a distinct capability from typeset OCR, so a run without them cannot clear
   an engine for something the product sells.
3. **A set in one language.** §22.1 makes English and MSA equal; an engine scored in one of
   them is unscored.
4. **An Arabic case with no transcription.** Its text layer cannot stand in for one (§32.88).

`tools/ocr_corpus.py` adds a fifth, upstream: a bucket is filled by **script detection over
the row's own truth**, never by the source's language label. Both times that check was absent,
a bucket filled with the wrong language and nothing announced it — the same lesson §10.7.1
records for OpenAlex's and DOAJ's Arabic flags.

## What a run decides

Nothing, by itself. The report records reading order, text fidelity and table structure per
engine **per language per modality**, plus failures, seconds and cost per page, and whether
each engine cleared the handwriting floor. An operator reads it and sets two configuration
values:

```
INGESTION_OCR_ENGINE=<winner>
INGESTION_OCR_HANDWRITING_ACCEPTED=true|false
```

That — plus moving one line between dependency groups — is the whole cost of the outcome,
which is what §10.3.4's engine-agnostic pipeline was built to make true: *"the bake-off's
outcome changes a configuration value and a dependency, not the pipeline."* Adopting Azure is
the second proof it works, and a harder one than the first: the winner is a **hosted service
rather than a library**, and the pipeline still did not change. What moved was a settings
value, an adapter behind `parsers.OcrEngine`, and four packages out of the ingestion image —
`paddleocr`, `paddlepaddle`, `rapidocr` and `onnxruntime`, roughly a gigabyte of ML runtime
replaced by an endpoint and a key.

Two things guard the second value. `runtime.HANDWRITING_CLEARED` refuses
`INGESTION_OCR_HANDWRITING_ACCEPTED=true` for any engine no run has cleared, so falling back to
a local engine cannot silently keep the claim; and an unset endpoint or key makes the engine
report unavailable, which withdraws images, handwriting and scanned PDFs from the accepted-type
registry rather than failing an upload a student has waited for (§32.44).

## Cost

The bake-off is §18.9 Group D spend, tagged `ocr_bakeoff` (§32.72), and it now reaches §25.2's
cost stream as well as this report. **It is the one activity that spends in both of the ledger's
cost shapes**: the adopted engine bills per *page* and is filed as a `vendor_call` against
`azure_document_intelligence`, `paddleocr-vl` runs on `INFERENCE_BASE_URL` and is filed as a
`model_call` from its own reported token usage, and the three local engines spend CPU on hardware
the image already pays for and are filed as nothing.

Every report still carries the activity name, the page count, the wall-clock and the cost per
engine — not as a substitute for the register but as the run's own account, checkable against
`uv run python -m tools.ledger --report register`. Before the vendor shape existed, a page had
nowhere to go in the ledger and this line read as zero there, which meant "never recorded" and
looked like "free".

The published run spent **$0.0094** in total, all of it on `paddleocr-vl`. The adopted engine
was scored on the **F0 free tier**, which allows 500 pages a month and bills nothing, so its
measured cost per page in that report is zero and is *not* the production figure. Production is
S0 at **$10 per 1,000 pages** for `prebuilt-layout` — the number §18.9 Group C carries, against
a corpus counted in `BatchReport.ocr_pages`. **The 2026-09-30 re-run ran on the billed S0
resource**, so the same pricing applies to it: 120 acceptance pages plus a 57-page capture sweep
is $1.77 at the catalogued rate, and the ledger files both against `activity = ocr_bakeoff`. The local engines' zero is a measured answer rather
than a missing one: their marginal cost is CPU on a machine the ingestion image already pays
for, which the seconds-per-page column prices instead.

### `prebuilt-read` was measured, and it is rejected

Read is **$1.50 per 1,000 pages against Layout's $10** — an 85% saving on the largest line in
§18.9 Group C, and the obvious question to ask before accepting the bill. It was run on all 86
cases through the shipped adapter, changing nothing but the model name.

| | layout | read | delta |
|---|---|---|---|
| ar typeset — fidelity | 0.931 | 0.924 | −0.007 |
| ar handwritten — fidelity | 0.793 | 0.792 | −0.001 |
| ar table — cells | 0.779 | 0.755 | −0.024 |
| en typeset — fidelity | 0.533 | 0.515 | −0.018 |
| **en handwritten — fidelity** | **0.808** | **0.551** | **−0.257** |
| **handwriting bar** (floor 0.75) | **0.793 ✓** | **0.551 ✗** | **fails** |
| seconds/page | 8.66 | 8.63 | −0.03 |

**Arabic barely moves and English handwriting collapses**, which takes the bar — the *worse* of
the two languages, because §22.1 makes them equal — from 0.793 to 0.551. The 85% saving buys
back precisely the capability this whole gate was run to establish, so it is not a saving. Read
also returns no paragraphs, no roles and no tables, and it is no faster.

`ANALYSIS_MODEL` stays a module constant rather than a setting, and this is why: the two models
are not interchangeable at the same price, they are different engines that happen to share a
vendor. Changing it is a re-run of this gate, not an environment variable.
