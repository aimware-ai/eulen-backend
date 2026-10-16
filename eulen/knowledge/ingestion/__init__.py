"""Documents becoming retrievable chunks (§7.6, §7.7, §10.3, §10.4, §32.28, §32.37).

**Two pipelines share a chunk schema and nothing else** (§32.28). The interactive
attachment path answers a student waiting on a lecture-slide upload in seconds; the batch
book-library path may spend minutes per document on rented capacity. Their latency,
quality and cost profiles are opposite, and treating them as one capability was named as a
blind spot in the research. What they share is `pipeline.py` — the route table, the
born-digital branch, the three quality gates and the chunker — and what differs is who
calls it, with what budget, and what it writes the result onto.

**Nothing here decides which engine parses.** Every engine sits behind `parsers.py`'s
`DocumentParser` protocol emitting §10.4's chunk schema, so §10.3.4's Arabic acceptance
bake-off changes a configuration value and a dependency rather than the pipeline
(`bakeoff.py` is the harness that settles it). The pipeline names routes; `runtime.py`
resolves routes to engines from settings; an engine whose dependency or model is absent
reports unavailable, and the accepted-type registry stops offering the types it served
(§7.6, §32.44).

**Flag rather than delete** (§10.3.3). All three quality gates write to
`corpus_chunks.quality_flags` and none of them drops a page: suspect content is marked and
resolved at the retrieval boundary where context exists, never discarded at parse time
where it is invisible.

**`licence_cleared_at` is null unless something recorded clearance** (§10.3.1). This
package never invents a clearance date for a textbook. The batch manifest carries what the
external legal process reported and nothing more, and `ranking.eligible` filters on the
column unconditionally — so an uncleared document is ingested, indexed, evaluable, and
unreachable by a student.
"""

from typing import Final

INGESTION_VERSION: Final = 3
"""The version of the pipeline whose output a `corpus_documents` row records
(`corpus_documents.ingestion_version`).

**Bumped when, and only when, a change makes the output of ingesting the same bytes different**,
because a bump makes the batch pipeline re-read every document below it — for a scanned book
that is the hosted OCR bill again. A fix to anything that does not change what is stored (a
retry policy, a log line, a limit) leaves it alone.

- `1` — the first build.
- `2` — page images are addressed (`corpus_page_images`), so a re-read gives a book the
  retained pages its citations are drawn over; the PDF sanitiser removes embedded-file and
  media annotations and outline actions it used to leave; a tagged PDF's sparse pages are no
  longer sent to OCR; a page that cannot be rendered enters the document as an empty page
  instead of vanishing; and a document's language is what its text says, not its owner's
  interface language. A book already ingested is read again once, on the first run after this
  ships, and then not again.
- `3` — the repetition gate (§10.3.3 gate 2) flags a loop whose only change from one repeat to
  the next is a number, which it used to score as no repetition at all; and it runs on the
  pages an OCR engine read rather than on every page of a document any of whose pages were
  scanned, so a born-digital page of a mixed document is no longer flagged for the
  repetition its text layer legitimately carries. Both change which chunks carry
  `repetition_collapse`. A scanned page is read again from its checkpoint, not from the
  vendor.
"""
