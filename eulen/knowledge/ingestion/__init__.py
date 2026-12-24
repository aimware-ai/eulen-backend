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

INGESTION_VERSION: Final = 6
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
- `3` — a page the structural parser failed on is read by OCR instead of dropped, or the file is
  refused (§32.86); a page set in a font that maps to no Unicode is routed to OCR instead of
  indexed as wrong letters (§32.86); a footnote is chunked as content instead of discarded as
  furniture (§32.87); the cells of a table reach the index, which they never did (§32.91); a line
  of the text layer the layout stage dropped is put back (§32.91); and every page of a paginated
  document is recorded, including one that read as nothing (§32.92). The repetition gate
  (§10.3.3 gate 2) also flags a loop whose only change from one repeat to the next is a number,
  which it used to score as no repetition at all, and runs on the pages an OCR engine read
  rather than on every page of a document any of whose pages were scanned, so a born-digital
  page of a mixed document is no longer flagged for the repetition its text layer legitimately
  carries; both change which chunks carry `repetition_collapse`. A book already ingested under
  an earlier version is read again once, on the first run after this ships: its scanned pages
  come from the OCR checkpoint and are not billed again, so what it costs is Docling's time,
  re-embedding its chunks, and OCR for the born-digital pages this version newly sends there. No
  production corpus existed when this was approved (2026-10-17), so the first deploy re-reads
  nothing; the bump is the marker for any development or test database that does hold
  documents.
- `4` — every chunk records how much of it repeats the chunk before (`carried_characters`), and a
  trailing fragment folded back into its predecessor no longer repeats the closing words that
  predecessor already ends on. On the text route, a Python or Markdown file is divided along its
  own structure — a definition, a fenced block — instead of at every blank line, and source,
  configuration and notebook text keeps its indentation and line ends instead of being trimmed to
  column zero at each block (`source.py`). A book is read again once; as for `3`, its scanned
  pages come from the OCR checkpoint, and no production corpus existed when this shipped
  (2026-10-19).
- `5` — on the text route, C, C++, C#, Rust, Go, Java, Kotlin, Swift, JavaScript, TypeScript, PHP
  and CSS files are divided where their brackets close instead of at every blank line, so a
  function holding a blank line stays one block (§32.99). Only text-route uploads change; a book
  is read again once under the same terms as `4`, and no production corpus existed when this
  shipped (2026-10-20).
- `6` — a paragraph holding a formatted word is one block instead of several, a list item keeps
  its number, and a table's formatted cells are written once. In a PDF, a number in an Arabic
  line keeps its digits in order; Arabic set in joined letter shapes is stored once; a displayed
  formula is kept; a paragraph that continues overleaf is divided at a sentence, each part cited
  to its own page; a running head is furniture, and a margin line on one page alone is content
  (§32.87); a figure drawn twice no longer sends its page to OCR; and a page past 40 megapixels
  is drawn smaller instead of left out. A slide's rectangles are the right way up. Citation
  files, workbooks and delimited files are read to their end, a table longer than one chunk
  keeps its rows, and a transparent or sixteen-bit picture is read as it looks. A book is read
  again once. As for `3`, its scanned pages come from the OCR checkpoint, so what it costs is
  Docling's time, embedding its chunks and pages, and OCR for the pages too large to draw
  before.
"""
