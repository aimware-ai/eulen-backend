"""The retrieval / knowledge layer.

§1 area 4 — §10. Established in Phase 7 (grounding, routing, silos, citation
enforcement), Phase 8 (external sources) and Phase 9 (book-library ingestion).

The book library, the academic source stack, Firecrawl, web search, and the
citation guarantee.

Retrieval walks a ranked source hierarchy and falls through it (§10.1.1, §32.71), which
is what keeps an incomplete book library and an unset provider key from being
load-bearing. Two rules travel with that and neither is negotiable: every source reports
one of §10.11's capability states, where **`error` is never presented as `empty`**; and a
non-academic source is never represented as an academic one (§22.4).

Every quoted span is verified to be a literal substring of its cited chunk before an
answer is finalised (§10.12). That is what makes the citation promise a guarantee rather
than a prompt.

**What Phase 7 built, and where each piece lives:**

| Module | Owns |
|---|---|
| `models` | §4.2's `knowledge` tables — documents, chunks, embeddings, `retrieval_events` |
| `corpus` | Writing and describing the corpus; the `absent`-versus-`empty` coverage query |
| `lifecycle` | A chunk when its document changes or goes away — superseding, purging, retention |
| `jobs` | The scheduled sweep that bounds what superseding retains |
| `sources` | §10.1.1's hierarchy as a registry, its budget, and §10.11's outcomes |
| `library` | The two internal rungs — the book library and the student's own material |
| `retrieval` | The descent: one walk down the hierarchy, and its complete record |
| `routing` | §10.2's one structured classification per turn, and its brief cache |
| `silos` | §10.5's scope-derived boost — metadata scoping, never separate indexes |
| `ranking` | §10.5's pipeline: hybrid arms → boost → adjustment → rerank → top-k |
| `rerank` | The cross-encoder stage, and the honest absence of one |
| `text` | Per-language text-search configuration, and §10.12's one permitted normalisation |
| `geometry` | §10.4's coordinate transform — rotation, `CropBox` offset, the round trip |
| `scope` | §10.6's per-turn narrowing — visible identifiers only, never a tier |
| `passages` | What the model reads: the region-B grounding block |
| `citations` | §10.12's two checks, and the single corrective regeneration |
| `events` | Writing `retrieval_events`, without ever failing the turn that produced them |
| `evaluation` | §10.13's two-tier harness and its versioned bilingual gold set |
| `runtime` | Which sources exist, at which priority, and whether each is available |
| `external` | Phase 8's three rungs, and the one choke point every fetched byte passes |
| `ingestion` | Phase 9's two pipelines: documents becoming rectangle-addressed chunks |
| `ingest` | The run-and-release `ingest` image's entry point (§30.1, §32.1) |

**Phase 8 replaced three `UnavailableSource` registrations with real rungs and changed
nothing else** — which was the point of registering them unavailable rather than leaving
them out. `external/` holds §10.7's academic stack, §10.9's paper-passage and web-search
rungs, and §21.4's security boundary in front of all of them; the descent, the capability
states, the citation guarantee and the honesty copy are exactly as Phase 7 left them.

**Phase 9 fills the corpus the internal rungs read, and changes none of the above.**
`ingestion/` holds §7.6's accepted-type registry, §7.7's route table, §10.3.2's
born-digital branch, §10.3.3's three quality gates and §10.3.4's engine-agnostic parse
contract — and it writes through `corpus.add_chunk` like everything else, so the lexical
arm can rank what it produced and §10.12 can verify a quotation against it.

**A replaced document retires its chunks; a removed one deletes them** (`lifecycle`).
`message_citations.chunk_id` is a real foreign key, so §6.2's promise that a citation
resolves to its passage is a schema fact — and every replacement path used to delete the
chunks it was replacing, which meant the first student to cite a source that later changed
took a foreign-key violation on the request path and lost that source silently and
permanently. Retiring the chunk keeps both halves: retrieval stops returning it, and the
citation still resolves. A student deleting their own Library item is the other intent and
still deletes, citations included.

**Two pipelines, one chunk schema** (§32.28). The interactive attachment path lives in
`chat/ingestion.py`, because `chat` owns the `attachments` table; the batch book-library
path lives here. What they share is `ingestion/pipeline.py` and nothing else.
"""
