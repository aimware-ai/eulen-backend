"""The retrieval / knowledge layer.

§1 area 4 — §10. The book library, the academic source stack, web search, and the citation
guarantee.

Retrieval walks a ranked source hierarchy and falls through it (§10.1.1, §32.71), which
is what keeps an incomplete book library and an unset provider key from being
load-bearing. Two rules travel with that and neither is negotiable: every source reports
one of §10.11's capability states, where **`error` is never presented as `empty`**; and a
non-academic source is never represented as an academic one (§22.4).

Every quoted span is verified to be a literal substring of its cited chunk before an
answer is finalised (§10.12). That is what makes the citation promise a guarantee rather
than a prompt.

| Module | Owns |
|---|---|
| `models` | §4.2's `knowledge` tables — documents, chunks, embeddings, `retrieval_events` |
| `corpus` | Writing and describing the corpus; the `absent`-versus-`empty` coverage query |
| `lifecycle` | A chunk when its document changes or is erased — superseding, purging, retention |
| `jobs` | The two sweeps: what superseding retains, and uploads nothing is working on |
| `reembed` | Giving every current chunk the configured model's vector (§32.14) |
| `sources` | §10.1.1's hierarchy as a registry, its budget, and §10.11's outcomes |
| `scope` | §10.6's per-turn narrowing — visible identifiers only, never a tier |
| `routing` | §10.2's one structured classification per turn, and its brief cache |
| `retrieval` | The descent: one walk down the hierarchy, and its complete record |
| `library` | The two internal rungs — the book library and the student's own material |
| `external` | The academic, paper-passage and web rungs, behind one security boundary |
| `silos` | §10.5's scope-derived boost — metadata scoping, never separate indexes |
| `ranking` | §10.5's pipeline: hybrid arms → boost → adjustment → rerank → top-k |
| `rerank` | The cross-encoder stage, and the honest absence of one |
| `charging` | Who pays for what a rung spends |
| `text` | Per-language text-search configuration, and §10.12's one permitted normalisation |
| `lexical` | How much a text already in memory bears on a question |
| `geometry` | §10.4's coordinate transform — a reader's box as the rectangle a highlight is |
| `passages` | What the model reads: the region-B grounding block |
| `citations` | §10.12's two checks, and the single corrective regeneration |
| `events` | Writing `retrieval_events`, without ever failing the turn that produced them |
| `runtime` | Which sources exist, at which priority, and whether each is available |
| `ingestion` | Documents becoming rectangle-addressed chunks |
| `ingest` | The run-and-release `ingest` image's entry point (§30.1, §32.1) |

**A replaced document retires its chunks; an erased one deletes them** (`lifecycle`).
`message_citations.chunk_id` is a real foreign key, so §6.2's promise that a citation
resolves to its passage is a schema fact. Retiring keeps both halves: retrieval stops
returning the chunk, and the citation still resolves. An operator's erasure is the other
intent and deletes, citations included; a student taking a file out of their Library only
hides it.

**Two pipelines, one chunk schema** (§32.28). A student's upload is read in seconds
(`ingestion/upload`), whichever block's table holds it, and the book library in a batch
(`ingestion/batch`). What they share is `ingestion/pipeline`.
"""
