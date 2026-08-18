# eulen-backend

Seed repository for **Eulen**, the Track B backend project of Aimware Labs.

## Status

Early-stage and documentation-only. This repository does not yet contain any
backend code, service, schema, or implementation. It currently holds the
initial research and design-principles documents that will inform Eulen's
product, UX, and architecture decisions once implementation work begins.

## What is Eulen

Eulen is the bilingual (English/Arabic) AI-powered study and research
assistant Aimware Labs is building for Track B, aimed primarily at Jordanian
and Levantine university students and academics. It is a separate product
and a separate backend from Track A's marketing-site backend
(`aimware-backend`) — no code, schema, or domain model is shared between the
two; the only link between them is a one-way analytics feed that Track A
consumes for internal reporting.

## Repository contents

### `EULEN_COMPETITIVE_LANDSCAPE.md`

Synthesis document drawing together six independent competitor research
passes (Perplexity, Elicit, Anara, SciSpace, Consensus, Paperguide). Surfaces
cross-competitor patterns relevant to Eulen's still-open design questions —
including citation grounding as the near-universal trust mechanism,
retrieval-before-generation as an architectural commitment, the absence of
any reasoning-depth toggle across the entire category, credit-metering
failure modes, and Arabic/RTL support as unclaimed market territory. This is
the entry point into the six underlying reports, which carry more
citation-level detail than is reproduced here.

### `doc/`

The six underlying competitor research reports that feed the synthesis
above:

- **`PERPLEXITY_RESEARCH.md`** — Perplexity's positioning as a general-purpose
  "answer engine" that expanded into Deep Research, Labs, Spaces, and the
  Comet agentic browser; citation UX, pricing, and student go-to-market
  strategy.
- **`ELICIT_RESEARCH.md`** — Elicit, which is more than a competitor: Eulen
  invokes the real Elicit product natively as a conditional research tool.
  Covers its multi-tool workflow structure, quote-anchored citation model,
  MCP server, and an independent finding that Elicit's real-world search
  recall falls well short of its own marketed benchmarks.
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

### `CLAUDE.md`

Design-principles reference governing how this project approaches product
and design decisions, adapted from Steve Jobs–style design philosophy:
simplicity first, starting from the user rather than the technology,
questioning defaults rather than just polling users, sweating the details,
and preferring coherence over fragmentation.
