# Eulen Competitive Landscape

**Purpose.** Six independent research passes, one per competitor, feeding into this synthesis. The goal was not to catalog features for their own sake but to surface UX patterns, infrastructure choices, and positioning language that could concretely inform Eulen — the bilingual (English/Arabic) AI study/research assistant Aimware Labs is building for Track B, aimed at Jordanian/Levantine university students and academics. This document is the entry point; it does not replace the six underlying reports, which carry far more citation-level detail than is reproduced here.

**Method, honestly reported.** Each competitor was assigned to one independent research agent, working from WebFetch (direct site retrieval) and WebSearch (independent reviews, comparison articles, press coverage) — no shared live-browser automation, since six agents ran concurrently. Two sites (Perplexity, SciSpace) returned HTTP 403 to almost all direct fetches; those two reports lean more heavily on secondary sources and flag this explicitly throughout rather than smoothing over the gap. Every claim in every report is labeled as an **observed fact** (source cited) or a **reasonable inference** (the agent's own reading). Where a competitor's own marketing pages contradicted each other — and this happened on nearly every site, especially around paper-corpus size and pricing — both figures are reported with the conflict flagged rather than silently resolved.

**One correction to the original research brief, worth stating plainly:** the brief's SciSpace example named a writing feature called "Scribe." No SciSpace-owned source, help article, or independent review uses that name anywhere — SciSpace's own branding consistently calls it the **AI Writer**. Treat "Scribe" as unconfirmed; the AI Writer is functionally what was being pointed at (autocomplete, inline citation insertion via a "Cite" button, journal auto-formatting).

---

## The six reports

| Report | Why it's here |
|---|---|
| [Perplexity](https://claude.ai/code/artifact/a646de18-5c98-423c-8d78-2be08e675a8d) | The general-purpose "answer engine" that expanded into research automation, agentic browsing, and commerce — the broadest product footprint in the set, and the clearest cautionary tale about feature sprawl confusing even professional reviewers. |
| [Elicit](https://claude.ai/code/artifact/a20c9dc8-2856-4e12-9b2d-9b4c964cf13c) | Not just a competitor — a literal infrastructure dependency. Eulen invokes the real Elicit product natively and conditionally, so this report is the most load-bearing of the six for architecture decisions, not just positioning. |
| [Anara](https://claude.ai/code/artifact/a6c772fe-baab-45be-92f7-18d813c4747b) | The founders' named UI/UX reference point. Read this one first if the question is "what does good feel like," not just "what features exist." |
| [SciSpace](https://claude.ai/code/artifact/9f40a7b2-308b-418f-8241-015f306562cb) | The broadest single competitor by raw feature count — writing, formatting, detection, paraphrasing, podcasts, PRISMA workflows — and the clearest example of what breadth costs in coherence and trust. |
| [Consensus](https://claude.ai/code/artifact/a5a9d46d-1d6e-4ba8-9d43-059b1ba1346c) | The most architecturally disciplined of the six about hallucination defense — retrieval strictly before generation, verbatim quote extraction, a named multi-agent pipeline. The strongest single reference for how to make an Elicit-grounded answer feel trustworthy. |
| [Paperguide](https://claude.ai/code/artifact/9f858648-05f3-42d2-a704-81009b78f8b8) | The closest audience overlap with Eulen — was a student-first tool, is now visibly repositioning toward enterprise pharma/HEOR buyers. The clearest real-world example of the audience-drift Eulen's tight voice spec is meant to prevent. |

---

## What the whole category has already converged on

Six independent products, researched independently, kept landing on the same handful of structural answers. When six competitors — none of them copying each other on this — arrive at the same shape, that shape is worth treating as validated, not novel.

**1. Citation grounding is not a feature, it's the entire trust architecture.** Every single competitor's core differentiator against a "raw chatbot" is some version of "every claim traces to a source you can check without leaving the product." The specific mechanism differs — Elicit and Consensus pair each claim with a *verbatim, non-paraphrased* source quote; Anara and SciSpace use inline clickable passage-level citations; Perplexity uses hover-preview cards plus a dedicated "reviewed sources" tab; Paperguide states it outright as an architectural property ("AI never decides here; it prepares the cited evidence... so reviewers decide faster"). This is the one pattern every report converged on independently, and it should be treated as close to non-negotiable for how Eulen surfaces any Elicit-grounded turn.

**2. Retrieval-before-generation, stated as an explicit architectural commitment, is the strongest version of that pattern.** Consensus is the most disciplined here — "we only use AI *after* we search the scientific literature," backed by a real, OpenAI-documented multi-agent pipeline (Planning → Search → Reading → Analysis) that assembles a grounded evidence set before any generation happens. Founder quote: *"If the system can't ground an answer in real evidence, it won't make one up."* This maps almost exactly onto how Eulen's routing layer should treat a conditional Elicit invocation.

**3. Nobody has a reasoning-depth toggle.** This is the single most consequential negative finding across all six reports. Every competitor that exposes any "how hard should the AI think" control does it by exposing *model choice* (Perplexity, Anara — pick GPT vs. Claude vs. Gemini) rather than a *reasoning-effort dial on one committed model*. SciSpace and Paperguide expose no such control at all — model behavior is entirely opaque, packaged as fixed named tools instead. **Eulen's planned Low/Medium/High reasoning-temperature toggle, decoupled from tool availability, does not have a direct precedent anywhere in this competitive set.** That's either a real, defensible differentiator or a UX Eulen is inventing without a market-tested reference — worth the founders knowing it's the former, explicitly.

**4. The whole category is racing to become invisible infrastructure other AI products call into, not just a destination site.** Elicit ships an MCP server built explicitly for silent third-party tool invocation. Consensus ships an MCP server plus a native ChatGPT app plus a paid API. Paperguide ships an MCP server on the *same shared credit pool* as its own UI (no separate API fee). This is the closest real-world precedent available for exactly the pattern Eulen needs — Elicit invoked silently by a routing layer, producing a cited result woven back into a chat turn rather than a hand-off to a separate destination.

**5. Credit-based metering is the near-universal answer to "how do we charge for AI work" — and its failure mode is consistent across every implementation that has one.** SciSpace, Paperguide, and (with an add-on) Anara all meter AI usage through a single credit pool spent across every feature. The shared failure mode, documented independently in three separate reports: **no pre-task cost estimate, so a single expensive agentic task can silently consume an entire month's allocation and hard-stop mid-task.** SciSpace's version of this ("Agent is on a Coffee Break") is the most severe and the most-complained-about pattern found in this entire research pass. This is directly actionable for Eulen's still-open 5-hour/5-day credit values (Concept §4.6): the specific numbers matter less than surfacing a remaining-budget indicator *before* a costly action commits, and hard-blocking before a multi-step tool call starts rather than partway through it.

**6. Retrieval scope, when it's made visible at all, is best handled as a per-query control with a smart default.** Anara's Library/Web/Auto toggle plus @-mention scoping is the cleanest implementation found — "what is the AI allowed to look at right now" is a first-class, turn-by-turn control, not a buried setting, with "Auto mode" doing the sensible thing by default for casual users. This is a strong reference pattern for making Eulen's RAG-silo scope (university → major → global) and conditional Elicit invocation legible without violating the no-internal-disclosure voice rule — describe *what was consulted*, never *how*.

**7. Independent, real-world verification consistently falls well short of vendor benchmark claims — across the entire category, not just one product.** This is the most important trust-calibration finding in the whole research pass. Elicit markets ~95–97% search recall/screening sensitivity against Cochrane reviews it selected; an independent 2025 peer-reviewed replication (Lau et al., *Cochrane Evidence Synthesis and Methods*) found real-world sensitivity averaging **~39.5%** across four from-scratch case studies, concluding Elicit "cannot be used as a one-stop shop." Consensus's own retrieval-before-generation architecture still produces documented non-reproducible search results and occasional summary drift, per independent reviewers. SciSpace's self-published benchmarks against Elicit and Consensus are vendor-run and unverified. **The lesson for Eulen: never let routing/UX copy imply an Elicit-grounded (or any RAG-grounded) answer is exhaustive or guaranteed-complete.** The honest, evidence-consistent posture — also consistent with VOICE's "experience claims only" principle — is presenting grounded answers as *well-evidenced*, never as *comprehensive*.

---

## Where they genuinely differ

| Dimension | What varies |
|---|---|
| **Positioning bet** | Depth-in-one-thing (Elicit: systematic-review rigor; Consensus: claim verification) vs. breadth-as-moat (SciSpace, Paperguide, Perplexity: unify discovery + reading + writing + formatting under one account) vs. general-purpose-with-a-research-mode (Perplexity, and to a lesser extent Anara). |
| **Audience discipline** | Consensus and Elicit keep a tight, coherent audience story (researchers who need defensible, auditable work). Paperguide and SciSpace both show visible strain between an original student audience and a newer, higher-paying enterprise/pharma pitch — with the tone and even the pricing page not fully reconciling the two. This is the single clearest cautionary pattern for Eulen's own single-audience voice discipline. |
| **Free-tier philosophy** | "Taste every headline feature, capped in volume" (Elicit — every tool present on the free tier, just smaller) reads as more generous and less resentment-inducing than "most capability fully locked until upgrade" (Anara, SciSpace, Paperguide — all independently criticized by reviewers as too tight to complete real work on). Consensus splits the difference: unlimited basic search, capped synthesis. |
| **Transparency about sources** | Consensus and Paperguide both name their actual source databases and ranking signals (Semantic Scholar/OpenAlex/PubMed; SJR/SNIP quality scores) as an explicit trust/credibility play. SciSpace and Anara are vaguer about provenance, and both have documented complaints about low-quality or predatory-journal sources surfacing without warning. |
| **Model disclosure** | Consensus is unusually specific (names GPT-5, describes its own multi-agent architecture, is the subject of a published OpenAI case study). Elicit discloses its model mix only incidentally (a security blog post, a changelog entry). Paperguide and SciSpace disclose nothing at all — AI behavior is presented as fixed, named tools with no visible model identity. |
| **Business-model risk exposure** | Perplexity carries real, active litigation exposure (publisher copyright/scraping lawsuits) baked into its core retrieval model — a structural risk worth being aware of if Eulen's own web-search/Firecrawl retrieval could face analogous exposure at scale. |

---

## A pattern none of the six have closed — Eulen's clearest opening

Every report that looked for it found the same gap, independently: **Arabic-language and RTL support is unclaimed territory in this entire competitive set.**

- Perplexity answers fluently in Arabic (and ~28 languages) but its interface chrome stays English-only, and it explicitly advises users to manually set a language preference rather than trust auto-detection.
- Anara claims "14+ languages" for file intelligence; Consensus offers 31 language options for translating output and reaches "150 languages" in its Deep Search corpus scope; SciSpace claims 75+ languages for the AI Writer and 13 for its browser extension. None of these claims extend to a localized, RTL-native *interface* — they're all output/translation capabilities layered onto an English-first UI shell.
- No competitor in this set was found to make any claim, anywhere, about dialect-aware Arabic (let alone Jordanian/Levantine-specific framing).

Eulen's committed full RTL UI support at MVP, plus a model that detects and mirrors the user's Arabic dialect at inference, is not catching up to an existing standard — it is filling a gap a well-funded incumbent (Perplexity) has visibly not closed even for a widely-spoken language. This is real market validation, not a hopeful assumption, and worth stating that plainly to the founders.

---

## Concrete ideas worth carrying forward

Ranked by how directly each maps onto a named, still-open Eulen design question (see `AIMWARE_CONCEPT.md` §4 and §5). None of these resolve an `[OPEN]` item on their own — they're reference patterns for whoever does.

1. **Layered "trust ladder" for Elicit-grounded answers** (RAG/citation UX). Consensus's meter → synthesis → per-paper snapshot → verbatim source is the most fully worked-out version of this; Elicit's universal quote-anchoring is the simplest. Either is a stronger reference than a bare citation list appended to a paragraph.
2. **Pre-commit cost/budget visibility before a costly tool call** (5h/5d credit UX, Concept §4.6 Open Risk #4). SciSpace's "Coffee Break" mid-task hard-stop is the clearest negative example in the entire research pass — whatever numeric values Eulen lands on, surface remaining budget *before* triggering an Elicit call or long agentic search chain, and block before committing rather than mid-task.
3. **Visible, per-turn retrieval-scope signal without disclosing mechanics** (RAG silo UX, no-internal-disclosure voice rule). Anara's Library/Web/Auto toggle is the cleanest shape; the transferable piece for Eulen is showing *what was consulted* in outcome terms, never *how* the silo/routing logic works.
4. **Frame Elicit-grounded answers as well-evidenced, never as exhaustive** (routing/UX copy, directly informed by the Lau et al. Elicit-recall finding above). This is as much a copy discipline as a UX one.
5. **A precise, reusable trust sentence for human-AI division of labor.** Paperguide's "AI never decides here; it prepares the cited evidence... so reviewers decide faster" is a strong template for explaining Elicit-grounded answers, memory-layer suggestions, or attachment analysis to a rigor-minded student without disclosing internals.
6. **Treat uploaded lecture recordings as a named, expected content type, not generic "audio files."** Anara's framing — transcribe a lecture "the same way you'd ask about a paper" — is a precise example of designing ingestion around how this *specific* audience actually produces source material.
7. **Reference-manager round-tripping (Zotero/EndNote/Mendeley import and `.bib`/`.ris` export)** is low-cost, high-goodwill, and every single competitor in this set ships it. Jordanian/Levantine university students are plausibly already using this tooling.
8. **Student-specific acquisition levers, offered as reference points only** (Eulen's tiering is `[DECIDED]`, not up for relitigation): Perplexity's Campus Strategist program plus a materially more generous student-referral cap (24 months vs. general users); Consensus's identity-verified 40% discount; SciSpace's "100 free credits, no card, just for being a student." Paperguide's own student discount appears to have quietly vanished during a 2026 enterprise-repositioning — a cautionary data point for what happens to student trust when that lever is removed without clear communication.

---

## What to bring back to the founders

- **The reasoning-temperature toggle is uncontested territory.** Worth confirming this is being treated as a deliberate bet, since no competitor validates it — it's differentiation, not catch-up.
- **The Arabic/RTL commitment is genuine market whitespace**, not merely a founder preference to be defended internally — every report that checked found the same gap.
- **The still-open 5h/5d numeric credit values** should be set with SciSpace's and Paperguide's free-tier complaints in mind: "too tight to complete real work" is the single most repeated independent-reviewer criticism across this whole research pass, and it lands hardest on exactly the price-sensitive student segment Eulen is built for.
- **Paperguide's audience drift (student tool → enterprise pharma pitch, mid-repricing, discount quietly dropped) is the sharpest cautionary tale found for why Eulen's tight, single-audience voice spec matters** as any future institutional/bulk-licensing tier (Concept §4.6, Open Risk #9) gets designed.
