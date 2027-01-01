# eulen-backend

Seed repository for **Eulen**, the Track B backend project of Aimware Labs.

## Status

**All twelve phases of `EULEN_BACKEND_IMPLEMENTATION_PLAN.md` are
implemented.** Phase 1 built the foundation, toolchain and deployable skeleton —
a typed, tested, observable FastAPI service. Phase 2 added the persistence
spine: Postgres with pgvector through SQLAlchemy 2.x async and Alembic, Redis
with its five key-prefix roles, private S3-compatible object storage with
content-addressed uploads and short-lived presigned reads, and the durable
due-work table the scheduler claims from. Vendor portability is enforced by
test rather than by intention.

Phase 3 added identity and the deny-by-default boundary every later phase
depends on:

- **Identity behind an interface** (§5.2) — a bearer token verified for
  signature, expiry, audience and issuer against a JWKS endpoint, with
  `users.id` an Eulen-owned UUID and the provider's subject isolated in
  `user_identities`. Supabase Auth is the launch implementation, and a test
  proves a second implementation resolves the same account.
- **Deny-by-default authorization** (§5.3) — one dependency per request,
  required by every route outside a reviewed `PUBLIC_PATHS` constant, with a
  sweep over the application's real route table holding that true as later
  phases mount routers.
- **The optional, non-blocking profile** (§5.4) — every field independently
  optional on one PATCH, no completion flag and no step order, with free-text
  university and major resolved onto reference entities by alias or stored as
  an uncurated one.
- **Abuse controls** (§6) — the email-verification gate, the disposable-domain
  signal and its scheduled refresh, correlated device signals with §6.3's
  escalation ladder, server-side Turnstile at the checkpoint, and Redis-backed
  per-user rate limiting.
- **§4.6's account soft delete**, and §5.6's fixed, bilingual
  `profile.context_changed` acknowledgement — never a model call.

Phase 4 added what a student may do, what it costs, and who pays — the layer
that had to exist before anything called a model (§0.3):

- **Subscriptions and billing** (§19) — Stripe or Dodo Payments, one in use
  per deployment (`BILLING_PROVIDER`, §32.165), Idle/Plus/
  Pro/Max, annual and monthly with annual defaulted, prices read from Stripe
  rather than configured, and a webhook receiver that verifies, persists the
  raw envelope, answers 200 and only then dispatches.
- **Two credit pools over four token buckets** (§18.2, §18.4) — the general
  pool and the separate web-search quota, each across a 5-hour and a 5-day
  rolling window, most-restrictive-wins, with every read and every charge atomic
  inside a Redis Lua script and mirrored to Postgres so a Redis flush degrades to a
  re-read rather than to granted usage.
- **Admit-then-charge and the exact-cost ledger** (§18.3, §18.5, §18.6, §25.2) —
  1 credit is $0.001 of cost; an action starts while both windows of its pool
  have something left, runs to its end, and is charged exactly what its calls and
  vendor units cost, which can take a window below zero until the refill covers
  it (§32.155). Nothing is held beforehand. The charge is priced at
  the append-only price catalog (`eulen/accounts/pricing/catalog.toml`), written line by
  line to `ledger_lines` with the price version, and reconciled nightly against
  Tinybird and monthly against every provider's and vendor's invoice. Every paid
  dependency is catalogued in the unit it bills, every billed call is cleared
  against the student's 31-day cost ceiling before it runs, and a daily spend fuse per billing account bounds what no
  student's window pays for (architecture §18.11).
- **Honest exhaustion** (§18.8) — remaining budget queryable at any time, and a
  hard block that names the window that bound, the exact reset instant and
  whether overage can be bought.
- **Institutional licensing** (§19.6) and **computed dormancy** (§32.58) — a
  paused plan rewrites nothing, so a resume is exact.

Phase 5 added the first real model call — metered, queued, purpose-tagged and
wire-correct:

- **The provider client** (§9.1, §9.2, §32.9) — a thin Eulen-owned
  serialization layer over the `openai` SDK, with the endpoint and model
  identifier as configuration and the model name disclosed nowhere.
- **The wire contract, implemented on day one** (§9.3) — assistant `content` is
  `""` and never `null`, `reasoning_content` round-trips, tool results are
  their own role, `stream_options.include_usage` is always on and usage reaches
  a consumer before completion, every request carries its `purpose` as a
  transport header, credentials resolve per request from a reference and errors
  name the entry point rather than the key, capability checks precede any
  credential or payload work, and accumulated attachment payload degrades
  oldest-first behind an explicit placeholder instead of hard-failing.
- **Reasoning temperature** (§9.5, §32.103) — a per-user default over exactly
  the levels the served model offers, configured by `INFERENCE_REASONING_LEVELS`
  and checked against the provider's catalogue at readiness: today `none`,
  `low`, `high` and `max`, with `high` the default and `low` the level Eulen's
  own calls run at. Each level goes on the wire under its own name, with no
  aliasing; the Low/Medium/High ladder that mapped one step above its namesakes
  (§32.34) was superseded on 2026-11-07. Tier-gated with a server-side refusal
  (Idle gets every level but the most intensive), and
  **structurally decoupled from tools**: the tool-selection function cannot
  receive the reasoning parameter, held by a test against the source tree.
- **Structured output** (§9.6, §32.10) — JSON-object mode, with the schema in
  one trailing message rather than in the system prompt, which would invalidate
  the prefix cache in front of the whole conversation (§32.32). The reply is
  repaired and validated here, and one that does not validate is asked for once
  more.
- **Admission control and saturation** (§20, §32.59) — a Redis-held concurrency
  semaphore sized to the provider's capacity, fronted by a three-class priority
  queue whose wait-time aging is structural rather than a timer, so the
  Standard class can never be starved. Load queues; it never hard-fails, and a
  queued turn carries no ETA and no position because neither is ever computed.
- **Provider failure** (§20.5) — an honest retryable error, the reservation
  released, and a circuit breaker that shifts admission into a queued posture
  rather than failing every request individually.

Phase 6 added a complete chat turn — persisted, assembled, streamed, remembered —
ungrounded, because retrieval arrived in Phase 7:

- **The conversation model** (§7.1–§7.4) — `threads`, `messages` as an append-only
  **DAG** with `parent_message_id`, and `generations`. An edit forks rather than
  overwrites, a resend is the same mechanism, an alternative response varies
  sampling with no user-facing setting, and a soft-deleted message is excluded
  from the client view **and** from context assembly.
- **Durability ordering** (§7.2) — the student's message and the `generations` row
  are committed before any expensive work, so a dropped connection reattaches to a
  turn that already exists.
- **Streaming and reattachment** (§7.5, §32.27) — SSE, every chunk mirrored to a
  Redis Stream keyed by `generation_id` and resumable via `Last-Event-ID`, with a
  single authenticated `GET /v1/events` for asynchronous notifications. No
  WebSocket layer anywhere.
- **Context assembly** (§8) — the three structural regions, one shared budget, and
  §8.4's strict priority order. Region B sits *after* the stable prefix rather than
  inside the system prompt, because putting per-turn content before shared content
  would destroy prefix-cache reuse on every turn (§32.29). **The
  safety-preservation property test** holds region A intact against adversarial
  inputs, and a turn that cannot fit region A plus the current message fails
  explicitly rather than shipping a truncated safety layer.
- **The memory layer** (§11) — `user_memories` with hybrid keyword/vector ranking
  capped at top-k, an LLM-mediated ADD/UPDATE/DELETE/NOOP lifecycle run
  asynchronously off the response path and idempotent per turn, panel CRUD where a
  student's delete is a real `DELETE` and a system supersession is not, precedence
  enforced deterministically where memory is applied, and graceful degradation: a
  memory-store failure answers the turn without memory rather than failing it.
  Every fact records the university and major it depends on and applies only while the
  student's profile still names them (§11.7): a change of either sets the old
  context's facts aside without writing to them, and changing back restores them.
  The per-user ceiling is enforced at the one write, under the student's lock: a
  student's own entry is refused at it (`409 memory_full`), and Eulen's inference
  makes room only from facts it wrote and the student never touched (§11.5, §32.77).
- **The memory write path as a security boundary** (§11.8) — only the student's own
  authored turns are extraction candidates; an assistant turn or a tool result
  never is.
- **Compaction** (§8.6, §32.31) — merge, never copy-forward, made structural: no
  function in the module accepts a previous summary, so a summary of a summary is
  inexpressible rather than merely avoided.

Phase 7 added grounding, and the citation promise stopped being a prompt:

- **The chunk and grounding schema** (§10.4, §32.38) — `corpus_documents`,
  `corpus_chunks` carrying `(document_id, page, bbox)`, and
  `corpus_chunk_embeddings` in a table of their own so re-embedding never
  rewrites a chunk row. The coordinate transform behind the promised highlight
  is implemented and checked against the page as PDFium draws it, turned and
  trimmed pages included.
- **The citation guarantee** (§10.12) — every quoted span is verified **in
  code** before an answer is finalised: a literal substring of the chunk it
  cites, with the cited page inside that chunk's span. A violation strips the
  citation and regenerates once at platform cost (§18.9 Group B); a second
  degrades to an explicitly uncited answer. A grounded turn therefore buffers
  its content until verification passes, because a fabricated citation that has
  already been read cannot be un-read — the trade is stated where it is made.
- **The source-priority hierarchy** (§10.1.1, §32.71) — sources registered with
  a priority and a health state, book library highest, descent bounded by a
  per-turn rung ceiling and a shared deadline. **The hierarchy is configuration,
  not control flow**: a lapsed vendor contract is a registration that reports
  unavailable, not a branch anywhere in the descent — Elicit's own removal on
  2026-09-18 was the first exercise of it, and it cost a deleted registration.
- **Capability states** (§10.11, §32.44) — `ok` / `empty` / `absent` / `error` /
  `not_checked` from every rung, recorded per turn in `retrieval_events` along
  with *why* a skipped rung was skipped. **`error` is never presented as
  `empty`**, and the distinction survives into the text the answer is written
  from.
- **The routing layer** (§10.2) — one structured call per turn at
  `purpose = router` on the internal rung, briefly cached per (thread, the
  message above, normalised turn) so a resend does not re-pay, with the
  deep-research escalation as a second threshold on the same classification
  and omitted entirely for a tier that cannot act on it.
- **Silos as metadata scoping** (§10.5, §32.39) — one index, metadata predicates
  and a scope-derived boost rather than three physical indexes, with the lexical
  arm lexed per language because Arabic morphology is not English morphology.
- **Per-turn scope control** (§10.6) — visible object identifiers only; a
  retrieval tier does not parse.
- **The retrieval evaluation harness** (§10.13, §32.45) — Tier 1 deterministic,
  zero-inference and **wired as a merge gate in CI**, reporting `recall@k`,
  `nDCG@k`, silo-fallback correctness, citation verifiability and
  capability-state correctness **separately per language**; Tier 2 the `ragas`
  LLM judge over all four of `faithfulness`, `answer_relevancy`,
  `context_precision` and `context_recall`, nightly and per release candidate,
  refusing to score Arabic until the judge's agreement is recorded and refusing
  to run at all if it cannot produce every metric. Both tiers gate on floors in
  `eval/gold/v2/manifest.json`, and a **missing** floor is a breach rather than
  a pass, so a gate cannot go green by ceasing to measure; Tier 2 also requires
  each metric to have scored 0.90 of the samples it can be asked about, per
  language, so a mean over a mostly failed run cannot pass, and each language
  must have retrieved a passage for 0.78 of its samples (`tier2_min_retrieval`),
  so a run in which most retrievals were empty cannot pass on the few that
  were not. The versioned gold
  set in `eval/gold/v2` holds 211 pairs over 215 real open-access documents,
  balanced English and Arabic (106/105), with the answers Tier 2 judges
  (regenerated 2026-10-22) and the Arabic judge validation's raw evidence
  committed beside them. That validation measured 0.8125 on the regenerated
  answers, at or above the 0.70 minimum after a pre-registered audit, so `v2`
  carries a `judge_agreement.json` and Arabic Tier 2 is not refused;
  `answer_relevancy` agrees under 0.70, and the second rater is an AI model,
  not a person;
  `eval/gold/v1` is kept as the historical record. `eval/gold/README.md` states
  plainly what the set is not yet, and why `v2` is a version rather than an edit.

Phase 8 filled the three rungs beneath the internal ones, and put a single
security boundary in front of all of them:

- **The retrieval-side choke point** (§21.4, §32.60), built *before* the sources
  that need it. Every externally fetched byte passes one function in one fixed
  order — `fetch → anti-bot gate → sanitize → trafilatura → chunk` — and no
  other route to the model exists: the fetch layer returns a response carrying
  no text, the cache stores only post-pipeline output, and a blocked page
  **raises** rather than returning content with a flag somebody can forget to
  read. The SSRF guard does **resolve-then-validate-then-pin**, so a public
  hostname whose record answers a metadata address on the second lookup is
  connected to the address that was actually validated; legacy IPv4 spellings
  are refused on syntax rather than by trusting a platform resolver; and every
  redirect hop is re-validated.
- **Credential scrubbing on every tool exception** (§21.1) before its text can
  reach the model or a log — including credentials in a query string, which the
  logging boundary's own rules do not cover. It matters because conversations
  are retained indefinitely: a key echoed into a `messages` row is permanent.
- **The fetch posture** (§32.61) — `robots.txt` is not consulted; honest
  identification, per-host limiting with adaptive cooldown, `429`/`Retry-After`
  obeyed in both of the header's legal spellings, and **authentication and
  paywall boundaries never bypassed**: a `401` is terminal, so no rung of the
  ladder can be reached by meeting a wall.
- **The escalation ladder** (§32.43) — `curl-cffi` → Firecrawl hosted →
  `playwright` as a **client** against a hosted Chromium over CDP, so rung 3
  exists without a browser binary in the image. Each rung is reached on a
  defined failure signal, never opportunistically: a refusal, a challenge, an
  page the pipeline made no document of after a precision and a recall pass, or a PDF that is
  mostly scan (a PDF with a text layer is read locally; rung 2 is the only OCR). A response
  that is not a page — an error status, JSON, an image — never escalates and
  never becomes a document. Rung 1 is pinned to every validated address and
  ignores proxy environment variables; rung 3 is a second renderer (it clicks
  and fills nothing), validates every request the browser makes, and is dormant
  until `BROWSER_CDP_URL` is set. Recurring monitoring reads down the same
  ladder (§14.3).
- **The academic stack** (§10.7) — OpenAlex, DOAJ, Crossref, arXiv and
  Springer's free tier, fanned out concurrently behind one rung and fused by
  reciprocal rank. PubMed/PMC's open-access subset stays registered in the stack
  but is not consulted: its measured English participation is net-negative
  (§10.7), so the plan excludes it. CORE and Semantic Scholar are built as
  first-class providers and run as a best-effort enrichment tier above the plan
  that ships — off until a founder names them, and never able to degrade the
  baseline (`FREE_STACK_RETRIEVAL_FINAL_REPORT.md` §14–15). Credibility signals order only the ties fused
  relevance cannot separate. **JSTOR is excluded outright**; Semantic Scholar's
  use is the founders' to approve (§10.7).
- **Language-agnostic retrieval** (§10.7.1, §10.7.3) — the student's language
  does not constrain the source language. Both upstream language flags are
  demonstrably noisy, so each candidate's language is resolved from its own title
  and abstract; a mislabelled work is relabelled and kept, never dropped, and the
  same English-first plan serves every question language.
- **Retraction exclusion** (§32.40) — retracted sources are excluded from
  grounding **entirely, not down-ranked**, consulted before ranking rather than
  as a penalty inside it, and refreshed by a scheduled sweep of Crossref and
  OpenAlex. A paper retracted after Eulen first saw it stops grounding answers,
  also where an earlier answer cited it or a research run gathered it (§32.164).
  One a student saved in their own Library is still used, and said to be
  retracted (§32.166).
- **Web search** (§10.9, §32.11) — **Brave primary and Tavily secondary** (the bilingual evaluation ran 2026-09-17) behind one protocol, drawing §18.2's **separate quota**: a spent web-search budget skips a rung and never fails a turn, recorded as `quota_exhausted` rather than folded into "not entitled".
- **The shared scraped-content cache** (§10.10) — keyed by URL hash,
  content-scoped and never user-scoped, with freshness from Firecrawl's own
  `changeTracking` where Firecrawl fetched the page and the local content hash
  elsewhere. A page the origin reports gone (`404`, `410`) is kept and refused for
  six hours rather than deleted, so the next turn can say the page went away
  instead of reporting `empty` — and it is asked for again afterwards.

Every external passage is written into `corpus_chunks` before it is returned, so
a citation can reference it and §10.12 can verify a quotation against the stored
text.

Phase 9 added the two pipelines that turn documents into retrievable chunks —
**separate pipelines sharing one chunk schema** (§32.28), because a student
waiting on a lecture-slide upload and a textbook on a rented batch machine have
opposite latency, quality and cost profiles:

- **The accepted-type registry** (§7.6) as a single declarative module: MIME
  type, magic-byte signature, ingestion route, size cap and risk mitigations,
  one row per accepted type. `GET /v1/capabilities/attachments` serves it
  **filtered by which engines this deployment actually has**, so the composer
  never offers a type the backend cannot process and there is no rejection state
  to design. Per-file caps only — 25 MB, and 200 MB for audio; **video is
  excluded**, so nothing else reaches the larger figure.
- **The declared MIME type is never trusted.** Every upload is re-derived from
  its bytes before a parser is chosen — by prefix for the formats that have one,
  by OPC part layout for the three OOXML formats that share `PK`, and by
  a decode-and-shape check for the text family, which has no header to have.
- **Upload hardening** (§7.6, §21.6) — `pypdf` structural sanitisation removing
  `/OpenAction`, `/AA`, embedded files, JavaScript and `/AcroForm`, compacted so
  the orphaned objects are gone from the bytes rather than merely unreachable;
  `.ipynb` parsed as JSON with stored outputs stripped; code files read as text
  and never executed, interpreted or written to a path.
- **`POST /v1/attachments` issues a presigned upload** (§26.2, §4.3) — the bytes
  never cross the API process, a file is kept under its SHA-256 once the ingestion
  has verified it, so two students uploading it share one object (§32.22), and the
  attachment-processing weight is reserved where the student is present so a
  refusal can name its binding window.
- **The born-digital versus scanned branch, before any OCR second is spent**
  (§10.3.2) — five near-free signals, taken **per page**, so a mostly
  born-digital textbook with a photographed appendix renders the appendix and
  nothing else. `Extraction.ocr_pages` is the instrument the tests assert on.
- **Three quality gates** (§10.3.3), all writing `corpus_chunks.quality_flags`
  under a **flag-rather-than-delete** discipline: per-page extraction confidence
  publishing its own precision and recall, n-gram repetition detection on OCR
  output, and a script/language mismatch check. None of the failures they catch
  throws an error; that is why they exist.
- **The engine-agnostic `DocumentParser` protocol** (§10.3.4) with Docling as
  the structural parser (§32.12), so §33.1 item 1's outcome changes a
  configuration value and a dependency rather than the pipeline. The acceptance
  gate itself ships as `tools/ocr_bakeoff.py` — reading order, text fidelity and
  table structure, **per engine per language including handwriting**, with
  `pdfplumber` as the measurement harness and a report that records the winner
  with its numbers.
- **The gate was run, and it picked Azure AI Document Intelligence** —
  `eval/ocr/acceptance-v1`, both languages, all three modalities, every case
  labelled `native-digital` or `scan` so a page read from a text layer is never
  averaged into one read from paper. Fourteen engines were scored; the adopted one
  reads Arabic typeset at 0.929 character fidelity (0.931 on the original 86-case
  set), and is the **only engine ever to clear §7.6's handwriting bar** — 0.808 on the
  120-case re-score, the *worse* of the two languages against the 0.75 floor, because
  §22.1 makes them equal. Adopting it cost a settings
  value, an adapter and a move between dependency groups; the pipeline did not
  change, which is the property the engine-agnostic design was built to buy.
  `eval/ocr/README.md` records the run, the losers and the limitations the numbers
  carry, and `ARABIC_OCR_CORPUS_SOURCING.md` records where the corpus came from
  — including why e-Marefa's subscription text is excluded as non-reproducible and
  how Arcif frames the Arabic academic journals it represents.
- **A measured capture-quality standard** (`eulen/knowledge/ingestion/capture.py`,
  §33.1 item 1). §33.1 item 1 calls scan capture quality the irreversible variable of
  the book-library programme; the standard applies locally — resolution, contrast,
  sharpness, underexposure and lossy-format compression — before any hosted call, and
  each threshold is read off the degradation curves in
  `eval/ocr/capture-quality-v1/report.json` rather than chosen.
- **`(document_id, page, bbox)` on every paginated chunk** (§10.4), with the
  structural parser's PDF points and the OCR engine's image pixels reconciled
  into one space, and a chunk that never spans a page break.
- **The `licence_cleared_at` gate** (§10.3.1) — copied from the manifest, never
  invented. An uncleared textbook is ingested, chunked, embedded and indexed for
  internal evaluation, and the retrieval query filters it out unconditionally.
- **Grobid** (§32.13) for the academic-reference lane, scoped to scholarly input
  by the batch pipeline containing no call to it at all.
- **Consuming the external deliverable** — the batch pipeline reads a JSON Lines
  manifest from object storage, incrementally and re-runnably, and **completes
  with an empty corpus**: a run against no manifest ingests nothing and exits
  zero, which is §10.1.1 making the scanning operation genuinely non-blocking.

Phase 10 added the Max-tier agentic layer — Deep Research with its
statistical stop condition, Council with panelists that differ by a trailing
role message rather than by a system prompt (§32.32), agent tasks over §14.2's
five scheduling semantics, skills with structurally capped privilege (§32.50),
and study groups with shared threads (§16.5.1). Phase 11 added the workspace — Library, Writer's three
sub-editors over structured JSON with attributable assistant edits (§32.54),
flashcards and quizzes, diagrams as validated specifications (§32.70), and
export with correct Arabic shaping in DOCX, XLSX, PPTX and PDF.

Phase 12 added the remaining user-facing surfaces, the Track A feed, and the
gates that permit go-live:

- **The Dashboard** (§17.1) — the widget set by tier, with **no payload at all
  for Idle** rather than an empty one, because until agent tasks and a real
  usage history exist there is nothing genuine to put on it. Every widget whose
  source is empty is *absent* rather than zeroed, and the usage widget reads
  **live** bucket state through the same `CreditService` a turn is admitted
  against — a stale remaining-credits number would defeat §18.8's whole purpose.
- **The streak** (§17.2) — consecutive days with a message sent *and answered*,
  a card review saved or three pages read, computed in the **student's local day** from a stored timezone, because a UTC
  boundary would fabricate a broken streak for a 1am session. The roll *counts*
  rather than increments, so §24.3's at-least-once execution cannot inflate a
  number the student is shown. **No notification exists for a broken streak**,
  and the category enum containing no such member is the mechanism.
- **The weekly recap** (§17.3) — a fixed weekly sweep over the seven days prior,
  where a week with nothing worth reporting produces **no recap and no
  notification**: silence is the default and there is no hollow "quiet week"
  path in the code. The measured facts are stored beside the one phrased
  paragraph, so "everything in it actually happened" is checkable afterwards.
- **Notifications** (§17.4, §32.56) — the closed seven-category enum, durable rows
  so an offline student sees them on return, and two transport-agnostic
  channels: §7.5's SSE stream and email behind a `Mailer` interface. A muted
  category produces nothing at all, and an unreachable channel costs a delivery
  rather than the fact.
- **The `activity` dimension** (§32.72, §18.9 Group D) — a second, independent
  axis on §25.2's cost stream, closed at nine values, so every development
  activity is summable on its own and product cost sits beside it one
  `GROUP BY` away. A student-attributed row **cannot be constructed** carrying a
  development activity, and the offline recorder cannot write `product`.
- **Vendor cost, as a first-class cost shape** (§25.2, §18.9 Groups C and F) —
  not everything Eulen pays for is a model call. A page read by the OCR service,
  a Firecrawl request, a Brave or Tavily search and an OpenAlex query are
  invoices with no token count, and the ledger used to report every one of them
  as zero: "never recorded", displayed as "free". Each row now declares a
  `cost_kind` and carries either a token measure or a vendor, a billing unit and
  a unit count. Dollars sum across both shapes, the measures are counted apart,
  a vendor that prices its own call is taken at its word, and a vendor nobody
  configured a price for is reported as **unpriced units** rather than as free.
- **The Track A feed** (§23.2, §23.3, §32.63) — the outbox drained at least once
  with `event_id` reused verbatim on retry, signed with HMAC-SHA256 over the
  **raw body bytes** that are actually sent, a `400` terminal and alerted, and
  §23.4's reconciliation counterpart returning outbox envelopes verbatim.
- **§4.5's remaining three streams** — the memory event log, retrieval telemetry
  and usage rollups, all through one append-only mechanism that never raises.
- **§25.3's monitored metrics**, alerted at the log level Sentry promotes, and
  honest about the two it cannot compute the way §25.3 words them.
- **§25.4's platform-side account export** — internal-only, service-
  authenticated, **audited before it runs**, credential-scrubbed by §21.1's own
  predicate, seven-day artifacts under their own storage prefix, and
  soft-deleted accounts included **and flagged**.
- **§21.7's transport hardening** — explicitly configured CORS that is never
  permissive, and a security-header set applied by a raw ASGI middleware so SSE
  is not buffered.
- **Launch-readiness instruments** — `tools/load_test.py` for §33.1 item 3,
  `tools/prefix_cache.py` for item 4 including §32.32's Council layout
  comparison, `tools/ledger.py` reproducing §18.9's register and the auxiliary
  share of a turn, `tools/reconcile_invoice.py` putting the provider's invoice
  beside the ledger, and `tools/economics_calibration.py` deriving §18.5's calibration
  record. Each records its own spend under its own `activity`.
  Items 1, 3, 4, 5, 6 and 7 have been **run**, and their reports are committed under
  `eval/ocr/`, `eval/pixel/` and `eval/launch/`; item 2 is superseded by the exact charge. `OPERATIONS.md` carries the runbook, the measured results
  and the secret-rotation procedure.

Alongside the service, the repository holds the decision and specification
documents that define Eulen — competitive research, the product/UX blueprint,
Eulen's voice specification, the memory architecture, the unit-economics
model, the backend architecture, the twelve-phase implementation plan and the
operational runbook — plus one executable Python package (`economics/`) that
makes the economics model runnable and testable.

## What is Eulen

Eulen is the bilingual (English/Arabic) AI-powered study and research
assistant Aimware Labs is building for Track B, aimed primarily at Jordanian
and Levantine university students and academics. It is a separate product
and a separate backend from Track A's marketing-site backend
(`aimware-backend`) — no code, schema, or domain model is shared between the
two; the only link between them is a one-way analytics feed that Track A
consumes for internal reporting.

## Running the backend

Python 3.13 and [`uv`](https://docs.astral.sh/uv/) are the only prerequisites.

```bash
uv sync --all-groups                     # create the environment from uv.lock
uv run pre-commit install                # lint, types and hygiene at commit time
uv run uvicorn eulen.main:create_app --factory --reload
```

`--all-groups`, because that is what CI installs and a development environment
that installs less does not fail the same way a deployment would. §32.44 makes a
parser's availability an **import probe**, so an environment without the `ingest`
group does not skip the ingestion tests the way a missing service skips its own —
it publishes a smaller accepted-type registry, and the attachment tests fail
asserting a PDF may be uploaded. `bakeoff` is the same shape one layer down:
`rapidocr` arrives with `docling`, and `onnxruntime` — the backend it defaults to
— is declared there. A deployment still installs groups per image, which is a
different question and is answered under *Deploying* below.

A fresh checkout runs with **no environment configured at all**. Every external
dependency is optional in the `local` profile, so `GET /health` returns `alive`
and `GET /health/ready` reports all three dependencies as `not_configured`
rather than failing. Production is the opposite: it refuses to boot without
`DATABASE_URL`, `REDIS_URL`, `INFERENCE_API_KEY`, both Stripe secrets and
`TRACK_A_SHARED_SECRET` (`config/production.py`).

To run against real services, put the credentials in a gitignored `.env` and let
`uv` put them in the environment. The settings layer deliberately does **not**
read `.env` itself — a second configuration source that the blank-value rule
does not cover would be a hole in that rule (§32.66):

```bash
uv run --env-file .env alembic upgrade head          # the release step (§30.4)
uv run --env-file .env uvicorn eulen.main:create_app --factory --reload
uv run --env-file .env python -m eulen.scheduler          # the due-work dispatcher
uv run --env-file .env python -m eulen.worker scheduled   # the scheduled-queue worker
```

The worker takes its queue as an argument rather than from the environment: one
process consumes one queue (§24.2), and which one is a fact about the command
that ran rather than configuration a deployment can get wrong silently. A queue
no phase has put jobs on refuses to start and says so.

### The local database

The test suite needs a real Postgres carrying `pgvector` — §29.3 exercises Postgres
and Redis as real services rather than stubs, and `tests/eulen/data/test_portability.py`
asserts the migration set needs **only** `plpgsql` and `vector`, which is what makes
"portable to Railway Postgres, or to any managed Postgres offering pgvector" a fact
rather than a claim.

Any such instance works. The one this checkout is configured against is a dedicated
**PostgreSQL 18.4 with pgvector 0.8.1**, created for this project alone under
`%USERPROFILE%\.eulen\postgres\18\data`, listening on `127.0.0.1:55433` only. pgvector was
built from source against that installation and reached through the cluster's
`extension_control_path`; `.env`'s own comments record the paths.

Port 55433 rather than 5432 so it never collides with the machine's other clusters, and
loopback only: it holds development data and has no business on a network. The suite
never touches the database `DATABASE_URL` names — it creates a throwaway database per
session and drops it — so the migration set is proved to build a schema from nothing on
every run.

### Bringing the local services up

The suite needs a real Postgres carrying `pgvector`, a real Redis, and — for the storage
tests — the real private bucket (§29.3). Only Postgres needs starting by hand:

```bash
# 1. PostgreSQL 18.4 + pgvector 0.8.1, on 127.0.0.1:55433 (the DATABASE_URL in .env)
%USERPROFILE%\.eulen\start-postgres.cmd          # stop-postgres.cmd beside it

# 2. Redis is the hosted development instance `REDIS_URL` in .env names (TLS, Redis 8).
#    Nothing to start. It is reached over the network, so a full local run is slow — every
#    Lua-scripted path pays a round trip — and CI, which runs a local Redis service, is the
#    fast measurement.

# 3. Run a suite with those values in the environment (the storage variables too, or the
#    storage tests skip locally; in CI they are required and their absence fails the build)
uv run --env-file .env pytest tests/eulen/workspace
```

Both services hold only development data. A test run creates a throwaway database per
session and drops it, and Redis is namespaced under `eulen:` (`eulen/data/redis.py`), so
neither accumulates state between runs. The one exception is pacing state that is
fleet-wide by design (§32.73): a suite that depends on it starts from a fresh key rather
than inheriting the last test's tokens (`tests/eulen/agent/conftest.py`'s `fresh_pacing`).

**PDF exports need WeasyPrint's system libraries** (Pango, HarfBuzz) and an Arabic font.
A Windows development machine usually lacks them, so the PDF-rendering tests skip there and
say why; CI installs them and imports WeasyPrint as its own step before the suite runs, so
they cannot skip there.

**Mermaid renders need a browser.** CI builds and runs the production `diagram-browser`
image (`deploy/diagram-browser/`) and the diagram tests render through it. Elsewhere they
start Playwright's own server with `python -m playwright run-server`, which needs a browser
installed once with `uv run playwright install chromium`; without one they skip and say why.

### The authorization boundary

Every request outside `PUBLIC_PATHS` resolves one principal, once, through
`eulen/accounts/dependencies.py`. In order: verify the bearer token against the
cached JWKS, rate-limit on the verified subject, then read the database — so a
flood costs a signature check against a cached key rather than a connection from
the pool, and an unauthenticated flood cannot spend a real student's budget by
guessing their subject. No network call happens inside a transaction: §6.3's
ladder is one short read, Turnstile is verified with nothing open, and the
account is created in a second transaction.

The security boundary is application code, not RLS (§32.21) — which is only
worth anything if the same tests that exercise the endpoints exercise the
boundary. `tests/eulen/accounts/test_authorization.py` walks the application's
real route table and asserts, per route, that it declares the dependency and
that it answers `401` without one. A route added in a later phase is covered the
moment it is mounted; one deliberately left public has to be added to
`PUBLIC_PATHS`, which is a constant in the authorization module and therefore
appears in the diff of whoever opens the hole.

### Bilingual by construction

§22.1 makes English and MSA equal, not primary-and-afterthought. Every
user-visible string this backend emits lives in `eulen/accounts/copy.py` as a
`LocalisedText`, which requires both languages — so there is no way to declare a
string while writing only one of them — and is resolved by
`users.preferred_language`, falling back to `Accept-Language` only where no
account exists yet. `tests/eulen/accounts/test_copy.py` holds the whole set to
the voice rules of `EULEN_VOICE.md` §4.4 and §5: no exclamation marks, no
institutional "we", no growth-marketing verbs, no placeholder text, and no
internal disclosure.

### The persistence layer

| Store | Reached by | Notes |
|---|---|---|
| Postgres + pgvector | SQLAlchemy 2.x async over `asyncpg`; Alembic for migrations | Standard PostgreSQL plus `pgvector` and nothing else. No vendor extension, no PostgREST, no vendor client, no database function as application logic, and RLS is not the authorization boundary — each asserted in `tests/eulen/data/test_portability.py` |
| Redis | `redis` over the standard wire protocol, TLS in production | Five key-prefix roles under one `eulen:` namespace; every cached value carries a required, positive TTL |
| Object storage | `boto3` against any S3-compatible endpoint | Private bucket, presigned reads expiring in 300s, content-addressed by SHA-256 so a fork shares its parent's objects rather than copying them |

`DATABASE_URL` is normalised rather than dictated: whatever scheme the host
emits (`postgres://`, `postgresql://`, with or without `?sslmode=`) is rewritten
onto `asyncpg` with the connect arguments it implies, so the string a platform
generated works unchanged. That is what makes "the database moves on a
connection string" (§32.67) true in practice rather than on paper.

Tests run against **real** Postgres, Redis and object storage (§29.3) — never
stubs. Each run creates a throwaway database, migrates it from nothing, and
drops it at the end, so `alembic upgrade` against an empty database is a tested
path on every run. A missing service skips locally; **in CI none may**: the workflow runs
Postgres and Redis as services, fails the build if it has no object storage, and
installs PDF's system libraries before the suite. **Every pull request and every merge to
`main` run the whole suite but one module**: `tests/eulen/inference/test_live_provider.py`
calls the paid provider, so it runs when somebody starts the `Live provider` workflow and
never by itself (§32.148).
A merge runs the storage tests against the real bucket; a pull request, which may hold no
secret, runs them against a throwaway S3-compatible store, in a job beside the rest.
Coverage is measured over `config`, `eulen` and `tools` with branch coverage, and a merge
enforces the floor, which is **95%**
(`pyproject.toml`), compared at two decimals — lines and branches together, so 94.99% fails
rather than rounding up to a pass. The XML report is uploaded as an artifact even when the suite
fails, so a red build still says where it stands.

**The suite runs in worker processes with work stealing** (`pytest-xdist`), and coverage is
collected across them by `pytest-cov`: `--cov-config` names this repository's own
`[tool.coverage.run]`, so `branch = true` and the greenlet-aware `concurrency` apply inside
every worker and the combined data file is what the floor reads. The gate runs two, one for each
vCPU of its runner; on four cores, four finish 3.7 times sooner than one process does. A machine
with fewer cores drops `-n 4` and gets the serial suite. On Windows — which has no `SIGALRM` for
`pytest-timeout` to raise into — a test that outlives its ceiling is reported as a crashed
worker as well as a failing test; every test in this suite stays under it, and the serial run
names such a breach directly.

The gates, each of which also runs in CI:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy                              # --strict
uv run python -m tools.model_experience  # the §9.8 declaration rule
uv run pytest --cov --cov-config=pyproject.toml -n 4 --dist worksteal && uv run coverage report
uv run python -m tools.retrieval_eval --tier 1   # §10.13's merge gate, memory arm included
uv run python -m tools.memory_eval report --check # B6's memory decision record
uv run python -m tools.gold_answers              # the answers Tier 2 judges
uv run python -m tools.judge_validation emit     # §32.45's Arabic judge validation
uv run python -m tools.retrieval_eval --tier 2   # §10.13's release gate
uv run --group ingest python -m tools.ocr_bakeoff --set eval/ocr/<name>  # §33.1 item 1
```

The retrieval gate needs `DATABASE_URL`; it builds and drops a database of its
own, so it never touches the one you are working in. It exits `1` on a
threshold breach and `2` when it could not run at all — a quality regression
and a broken gate are different problems, and a job that silently stopped
measuring must not look like one that measured and passed.

## The API description

A local backend shows its OpenAPI document at `/docs`; a deployment serves neither the page nor
the document (`EULEN_BACKEND_ARCHITECTURE.md` §26.1). To hand it to a client team, write it to a
file that names the live API as its server, which needs no database or other service:

```bash
uv run --frozen python -m tools.route_surface document eulen-openapi.json
```

Nothing is corrected by hand afterwards: what every route shares is added by
`eulen/accounts/openapi.py`, and `tests/eulen/test_api_description.py` refuses a stream described
as JSON, a route without the error answer, and a null Apple's Swift OpenAPI Generator cannot read.

## Deploying

Railway, with the Nixpacks builder. Each service's settings are set on the
service from the table in `OPERATIONS.md` §1. `.python-version` pins 3.13 and
`uv.lock` is committed, so the build resolves exactly what CI tested.

`Procfile` declares all four process roles of §30.1 — `api`, `worker`,
`scheduler`, `ingest` — with one worker entry per queue class, since the classes
exist to be scaled against each other (§24.2). **All of them are now live**:
`worker-long-running` runs §7.7's attachment and Library-upload ingestion, `ingest`
is §10.3's book-library batch (a run-and-release process, not a queue: there is no
batch queue class), and §7.9 added `worker-interactive`, where every chat
turn now runs so that a dropped connection or a deploy no longer ends an answer.
`scheduler` is verified to start by an actual
subprocess test, and ARQ's refusal to start on an empty registry is asserted in
`tests/eulen/test_worker.py` rather than described in a comment — the test
derives the live entries from the job registry, so a phase that adds a job to an
idle queue and forgets its `Procfile` line fails the build.

**Three of the processes install more than the runtime dependencies.**
The document-processing set — `docling`, `pdfplumber` and the adopted OCR engine's
SDK — is what only those three ever import, and §32.1 puts
ingestion in its own image for exactly that reason. The weight left
in it is `torch`, behind Docling's layout models; the OCR half is an endpoint and
a key, because §10.3.4's acceptance gate selected a hosted service and the four
local engines it beat moved to the `bakeoff` group.

A service asks for the group with one Railway variable, `EULEN_INGEST_GROUP=1`, which
`nixpacks.toml`'s install phase reads before running
`uv sync --frozen --no-dev --group ingest`:

| Service | `EULEN_INGEST_GROUP` |
|---|---|
| `api`, `worker-long-running`, `ingest` | `1` |
| Every other service in the `Procfile`, `console` included | unset |

One lockfile still governs all of it (§32.2). **`api` asks because §32.44 makes
availability an import probe in the process that answers it** — and the process
that answers `GET /v1/capabilities/attachments`, and validates
`POST /v1/attachments` against the same answer, is `api`. Without the group it
does not merely publish fewer routes: production refuses to start, because hosted
OCR is an extension it cannot honestly run without (`Unavailable.REFUSES`); a
test in `tests/eulen/test_extensions.py` holds that refusal.
No other service parses an upload: a turn reads what ingestion already extracted.
`worker-interactive` and `worker-scheduled` do read the text layer of a PDF fetched
from the web, with `pypdfium2` and `pypdf` from the base set (§32.82), and
`worker-interactive` shows the model an attached picture, with `pillow` and `pi-heif`
from the same set. `tests/eulen/test_nixpacks.py` holds the install phase, the
opt-in guard, that the group contains the OCR SDK and the document parsers while the
base set does not, and that the base set contains what reads a fetched PDF and an
attached picture.

Migrations run as a **release step, never at boot** (§30.4): `api`'s
pre-deploy command is `alembic upgrade head`, followed by
`python -m eulen.accounts.catalogue sync`, which loads the academic catalogue this
release carries, once (`OPERATIONS.md` §8a). Every migration is
backward-compatible with the previous application version — expand, migrate,
then contract in a later release — so rolling back the code never needs a
down-migration against live data.

Variables the `api` service needs on the first deploy:

| Variable | Value |
|---|---|
| `EULEN_ENV` | `production`, on **every** service — the workers and the scheduler as well as `api`. The profile is never inferred. A checkout without it runs `local`, but a hosted process (`RAILWAY_ENVIRONMENT_ID` set) runs only `production`: it refuses to start without it, and refuses `local` or `test` if named, because those profiles require none of the variables below and serve `/docs` and `/openapi.json`. Nothing in the repository can set it: Railway reads variables from the service |
| `EULEN_INGEST_GROUP` | `1` on `api`, `worker-long-running` and `ingest`; unset on the other services. `nixpacks.toml`'s install phase reads it and adds the `ingest` dependency group (`uv sync --frozen --no-dev --group ingest`). An `api` without it refuses to start in production, because hosted OCR is an extension it cannot run without (`Unavailable.REFUSES`); no other service parses an upload, so the rest, `console` included, stay on the base set |
| `SENTRY_DSN` | The project DSN. Scrubbing is configured unconditionally at initialisation (§21.7), so there is no follow-up step |
| `SENTRY_RELEASE` | Optional; attaches an error to a specific deploy |
| `BILLING_PROVIDER` | Which payment processor the deployment uses: `stripe` (the default) or `dodo` (§19.1). Production also requires the secrets of the one it names, and asks nothing of the other: `STRIPE_SECRET_KEY` and `STRIPE_WEBHOOK_SECRET`, or `DODO_PAYMENTS_API_KEY`, `DODO_PAYMENTS_WEBHOOK_KEY` and `DODO_PAYMENTS_METADATA_SECRETS`. Changing it where there are paying customers is a procedure (`OPERATIONS.md` §5, "Changing the payment processor") |
| `DATABASE_URL`, `REDIS_URL`, `INFERENCE_API_KEY`, `TRACK_A_SHARED_SECRET`, `INGESTION_OCR_ENDPOINT`, `INGESTION_OCR_API_KEY` | Required — the process exits during settings construction without them, naming all that are missing in one error. The OCR pair joined the set when the gate chose a hosted engine (§10.3.4): an absent endpoint is not a skipped rung, it is a scanned PDF accepted and then refused. They are required so that a deployment cannot silently be missing one later, whether or not the phase deployed today reads them |
| `IDENTITY_ISSUER`, `IDENTITY_JWKS_URL`, `IDENTITY_AUDIENCE` | The OIDC coordinates of the identity provider (§5.2). Not narrowed to required, because a deployment without them is one nobody can sign in to rather than one that silently misbehaves — the failure names itself on the first request |
| `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile's server-side key (§6.1). Absent means §6.3's challenge rung cannot be satisfied, which is the safe direction: configuration is not availability, and its absence is not a pass |
| `DISPOSABLE_DOMAIN_LIST_URL`, `DISPOSABLE_DOMAIN_REFRESH_HOURS` | Where §5.1's maintained blocklist comes from and how often it refreshes. Both carry documented defaults; the list is a signal, never a rejection |
| `ABUSE_*_THRESHOLD`, `ABUSE_CORRELATION_WINDOW_HOURS`, `RATE_LIMIT_PER_USER_PER_MINUTE` | §6.3's ladder and §6.4's limit, as configuration with documented defaults — §6.3 names its thresholds and numbers none of them, so tuning against measured abuse is a configuration change rather than a deploy |
| `FETCH_HOST_REQUESTS_PER_MINUTE`, `FETCH_HOST_PENALTY_SECONDS` | §21.4's per-host fetch politeness — 60/min (1/s, with a burst of 6) and a 60s cooldown, both with documented defaults. A refusal drops that URL rather than waiting, so lowering these trades retrieval coverage for caution |
| `DISABLED_RETRIEVAL_PROVIDERS` | §32.44's availability fact for every outbound content vendor — a JSON array such as `["arxiv"]`, default empty. The four keyless academic providers (`doaj`, `crossref`, `arxiv`, `pubmed`) report available unconditionally, so without this no configuration could stop Eulen calling a vendor. Per-vendor rates are vendor facts and live in `eulen/knowledge/external/pacing.py`, not here (§32.73, §30.3) |
| `RETRIEVAL_RERANKER_MODEL`, `RETRIEVAL_RERANKER_TIMEOUT_SECONDS`, `RETRIEVAL_RERANKER_MAX_RETRIES`, `RETRIEVAL_RERANK_CANDIDATES` | §10.5's rerank stage — **hosted on the model gateway** (`MODEL_GATEWAY_*`), every value optional with a documented default. Unset means the honest absent state (§32.44), never a broken deployment, because the four stages in front of it already rank. `cohere/rerank-5-fast` is selected and not enabled until re-evaluated. See `OPERATIONS.md` §"The rerank stage ships hosted" |
| `INFERENCE_BASE_URL`, `INFERENCE_PROVIDER`, `INFERENCE_SERVICE_TIER`, `INFERENCE_MODEL`, `MODEL_GATEWAY_BASE_URL`, `MODEL_GATEWAY_PROVIDER`, `EMBEDDING_MODEL`, `VISUAL_EMBEDDING_MODEL` | Who serves the chat turn (DeepSeek), which gateway serves every other model (OpenRouter), and which retrieval models the turn runs — `INFERENCE_MODEL` is not narrowed to required, but a deployment without it cannot price a turn, so it is set everywhere. These are also what §18.5's predictions were calibrated against: **the values that must be set are `eval/economics/calibration.env`**, the committed statement the `calibrate` job runs with and the record carries. A deployment configured otherwise still runs, and reports the difference at startup (`eulen.accounts.credits`) rather than being assumed correct. Changing any of them, or a calibration input the code defaults (`holds.COST_SETTINGS`), needs a re-measurement — the suite fails until one is committed |

`api`'s deploy health check is `/health/ready`. That became the
better target once Phase 2 registered real Postgres, Redis and
object-storage probes: an instance that cannot reach its database should not
take traffic. A configured-but-failing dependency returns `503`, so a degraded
instance leaves rotation without anything having to parse JSON.

## Repository contents

### The backend service — `eulen/`, `config/`, `tests/`, `tools/`

`eulen/` is the application: a modular monolith whose eleven packages are
§1's eleven functional areas, so the architecture is legible in the directory
tree, plus `eulen/services/`, the platform-services tier holding the code two
or more blocks need and no block owns (`EULEN_MODULAR_MONOLITH.md` §3.4), and
two cross-cutting packages the packages use rather than belong to —
`eulen/observability/`, the logging, redaction, error-reporting and health
layer they all emit through, and `eulen/data/`, the Postgres, Redis and
object-storage layer they all store through. Neither holds domain code, and the
dependency direction for both is one-way, held by test.

The process roles that are not the API sit beside them as top-level modules:
`eulen/main.py` (`api`), `eulen/worker.py` (`worker`) and `eulen/scheduler.py`
(`scheduler`).

Each feature package declares what it contributes — routes, jobs, schedules,
settings, model-visible text, metered actions — in its own `manifest.py`.
`eulen/registry.py` imports every manifest by name, and all three roles serve
what it lists once `eulen/blocks.py`'s startup check has proven each enabled
block can run. `[tool.importlinter]` in `pyproject.toml` holds the boundaries
between packages, with every known violation listed and only ever shrinking;
`EULEN_MODULAR_MONOLITH.md` is the map, the boundaries and the plan.

`config/` holds settings and never domain code: four profile modules
(`base` / `local` / `test` / `production`) declaring every environment
variable the backend reads, with provider-agnostic names and a blank value
treated as an error rather than as an unset one.

`tests/` mirrors the packages it covers. `tools/` holds what runs against the
repository rather than in the service: the `## Model Experience` lint rule,
which requires any module contributing model-visible content to state what text
it puts in front of the model, what that costs and whether it invalidates
prefix-cache reuse; and `tools/retrieval_eval.py`, §10.13's two-tier retrieval
evaluation harness, whose Tier 1 gates every merge.

`eval/` holds the versioned gold set that harness scores against —
`eval/gold/v2/` with its manifest, its corpus, its labelled pairs and its
thresholds, and `eval/gold/v1/` beside it as the historical record. Data rather
than code, and versioned by directory: a change that alters what a metric
*means* is a new version directory beside the others rather than an edit that
makes yesterday's score incomparable with today's.

### `EULEN_UX_BLUEPRINT.md`

The authoritative product and UX blueprint — Point A (first contact) through
Point Z (long-term retention). Covers Eulen's identity and positioning,
target users, value proposition, information architecture (Chat, Library,
Writer, Dashboard), end-to-end user journeys, core interaction patterns
(citation/grounding UX, deep-research escalation, memory), the full feature
set including agent tasks and skills, pricing/limits/entitlement UX, and
retention mechanics. Built directly on top of `AIMWARE_CONCEPT.md` §4 —
every `[DECIDED]` item there is a hard constraint here, every `[OPEN]` item
stays explicitly open (see the blueprint's own §14) rather than being
silently resolved. This is the document the backend implementation plan is
built from.

### `EULEN_BLUEPRINT_AUDIT.md`

The skeptical, evidence-based self-audit of the blueprint — every substantive
claim classified against what is genuinely settled, what is a reasonable but
unconfirmed inference, and what was a real fork picked silently. Each fork it
surfaced carries the founder decision that resolved it and the blueprint
section that now specifies it.

### `EULEN_VOICE.md`

Eulen's own voice and character specification, founder-authorized to
supersede `AIMWARE_VOICE.md` §5.6 for Eulen's product surfaces specifically.
Defines Eulen as a first-person character — precision drawn from Elicit,
quiet credibility drawn from Anara — distinct from Aimware Labs' own
institutional marketing voice, while carrying forward the genuinely
essential constraints (no internal disclosure, no demographic address, no
fabricated claims, no named-competitor comparisons, humor-free failure
states). `AIMWARE_VOICE.md` remains fully authoritative for Track A and for
how the lab itself talks.

### `EULEN_MEMORY_ARCHITECTURE.md`

The contextual memory layer's architecture: a structured-fact-primary,
vector-secondary hybrid built bespoke on Postgres, with the storage
schema, the LLM-mediated ADD/UPDATE/DELETE/NOOP lifecycle, precedence
handling, retrieval bounds, reliability posture, and the write-path security
boundary. Synthesized from the five memory research passes:
`MEMORY_BEST_PRACTICES_RESEARCH.md` and the four in `docs/evaluations/memory/`.

### `EULEN_UNIT_ECONOMICS.md`

The unit-economics model: real inference cost per interaction, the fixed-dollar
credit and the exact charge, the expected usage distribution, the dual-window credit
allowances, the Jordan growth and concurrency model, and the institutional
volume-discount schedule. Carries the live per-tier 5h/5d credit values and
points at `economics/` for anything re-derivable.

### `EULEN_COMPETITIVE_LANDSCAPE.md`

Synthesis document drawing together six independent competitor research
passes (Perplexity, Elicit, Anara, SciSpace, Consensus, Paperguide). Surfaces
cross-competitor patterns relevant to Eulen's design — including citation
grounding as the near-universal trust mechanism, retrieval-before-generation
as an architectural commitment, the absence of any reasoning-depth toggle
across the entire category, credit-metering failure modes, and Arabic/RTL
support as unclaimed market territory. This is the entry point into the six
underlying reports, which carry more citation-level detail than is
reproduced here.

### `PRICING_PSYCHOLOGY_REPORT.md` and `APP_RETENTION_PSYCHOLOGY_PLAYBOOK.md`

Two distillations of single, unverified social-media source material —
pricing/paywall psychology and retention psychology respectively. Both are
directional inspiration only, subordinate to decided architecture and to the
honesty standard `CLAUDE.md` §1 sets, and each carries its own provenance
caveat.

### `OPERATIONS.md`

The operational runbook and the secret-rotation procedure — Phase 12's own
deliverable (§12). It states what runs and where, what `/health/ready`'s three
states mean, every recurring schedule and what it does, §25.3's monitored
metrics with the first action for each alert, the incident procedures for a
backing-up outbox, a failing provider and an unreachable Redis, a rotation row
per secret with its blast radius, and the commands that settle §33.1's
empirical items. It introduces no architecture: where it states a rule the rule
is cited, and where it states a procedure the procedure is written against the
code as it exists.

### `economics/`

An executable, tested Python package (`eulen_economics`) that makes
`EULEN_UNIT_ECONOMICS.md`'s methodology runnable: action costing, dual-window
bucket enforcement, tier derivation, usage distributions, Monte Carlo
population simulation, peak-concurrency estimation, the Jordan growth model,
and the institutional discount sweep — all driven by one swappable, immutable
`EulenEconomicConfig`. `python run.py` regenerates
`economics/EULEN_ECONOMIC_SIMULATION_RESULTS.md`, the generated report
carrying the live numbers. See `economics/README.md`.

### Research reports

The underlying research reports. The six competitor passes feeding the
synthesis above are in `docs/evaluations/competitors/` and the four
memory-framework evaluations in `docs/evaluations/memory/`; the reports on
the knowledge layer, the inference provider comparison, usage limits and
forecasting, and memory best practices sit at the repository root.

**Competitor research** (`docs/evaluations/competitors/`):

- **`PERPLEXITY_RESEARCH.md`** — Perplexity's positioning as a general-purpose
  "answer engine" that expanded into Deep Research, Labs, Spaces, and the
  Comet agentic browser; citation UX, pricing, and student go-to-market
  strategy.
- **`ELICIT_RESEARCH.md`** — Elicit, researched when it was more than a
  competitor: Eulen invoked the real Elicit product natively as a conditional
  research tool. **Removed as a dependency and as a candidate on 2026-09-18**
  (architecture §10.8); the report is kept for its quote-anchored citation model,
  MCP server, and an independent finding that Elicit's real-world search recall
  falls well short of its own marketed benchmarks — a lesson that outlived the
  vendor and still binds every academic source's grounding UX.
- **`ANARA_RESEARCH.md`** — Anara, the founders' named UI/UX reference point.
  Covers its library/workspace interaction model, per-query
  Library/Web/Auto retrieval-scope toggle, and citation-grounded writing.
- **`SCISPACE_RESEARCH.md`** — SciSpace, a breadth-first platform spanning
  search, writing, formatting, detection, paraphrasing, and podcasts.
  Covers its credit-metering system and a documented failure mode where a
  single task can consume a month's budget.
- **`CONSENSUS_RESEARCH.md`** — Consensus, notable for a disciplined
  retrieval-before-generation architecture and a layered trust structure
  (Consensus Meter, synthesis, per-paper snapshot, verbatim source).
- **`PAPERGUIDE_RESEARCH.md`** — Paperguide, the closest audience overlap
  with Eulen's student base, but now showing visible tonal and pricing drift
  toward an enterprise pharma/HEOR audience — treated as a cautionary
  example of audience drift.

**Knowledge layer and inference:**

- **`ACADEMIC_SOURCE_RESEARCH.md`** — the academic/scientific source stack:
  which corpora and APIs are actually reachable, at what price, under what
  licence, plus the credibility-signal and retraction-exclusion options
  available for free.
- **`INFERENCE_PROVIDER_COMPARISON.md`** — the managed-provider comparison
  behind Eulen's standing inference arrangement: real per-token pricing,
  throughput and uptime telemetry, and the model/provider recommendation.

**Usage limits and forecasting:**

- **`USAGE_LIMIT_RESEARCH.md`** — the dual rolling-window enforcement
  algorithm, and the first cost model built against it.
- **`USAGE_FORECASTING_METHODOLOGY.md`** — how to estimate a usage
  distribution before launch: heavy-tailed shape, P95:P50 ratios, seasonal
  academic-calendar timing, and the aggregate/concurrency method.
- **`COMPARABLE_USAGE_BENCHMARKS.md`** — real comparable-product usage
  benchmarks (large conversation-log datasets, tutoring studies, and
  OpenAI's own telemetry-tuned rolling-window rate limit) used to
  stress-test the credit allowances.

**Memory layer:**

- **`MEMORY_BEST_PRACTICES_RESEARCH.md`** — a first-principles survey of
  production memory architectures (MemGPT/Letta, Mem0, Zep/Graphiti,
  Anthropic's memory tool, ChatGPT's saved memories).
- **`MEMORY_EVAL_TENCENTDB_AGENT_MEMORY.md`**, **`MEMORY_EVAL_LANGCHAIN.md`**,
  **`MEMORY_EVAL_LLAMAINDEX.md`**, **`MEMORY_EVAL_VLLM.md`**
  (`docs/evaluations/memory/`) — four
  independent technical evaluations of candidate frameworks, each read at
  source-code level where documentation was ambiguous. All four feed
  `EULEN_MEMORY_ARCHITECTURE.md`.

### `CLAUDE.md`

Governing instructions for how an agent works on Eulen, merging four layers
under one stated precedence order: Eulen's already-decided architecture,
simplicity as the default lens, growth/retention and pricing psychology, and
engineering discipline. The product and design principles are adapted from
Steve Jobs–style design philosophy — simplicity first, starting from the user
rather than the technology, questioning defaults rather than just polling
users, sweating the details, and preferring coherence over fragmentation.
