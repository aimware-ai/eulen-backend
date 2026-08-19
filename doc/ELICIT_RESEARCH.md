# Elicit (elicit.com) — Competitive Research Report

Researched via WebFetch (primary marketing site, help center, blog, docs) and WebSearch
(independent reviews, academic literature, funding/company history). No live browser
automation was used, per instructions. All claims are marked as either **Observed** (stated
directly by an official Elicit source, cited) or **Inference** (this report's own reading).
Where independent, non-Elicit sources contradict Elicit's own marketing claims, both are
shown side by side.

---

## 1. Overview & Positioning

**Observed.** Elicit's homepage headline is "Elicit helps researchers be 10x more
evidence-based," with the subheadline "Use AI to search, summarize, extract data from, and
chat with over 125 million papers" ([elicit.com](https://elicit.com)). Elsewhere on the same
site (pricing, docs, blog) the corpus size is consistently given as "138 million" or "138M+"
papers plus "545,000 clinical trials" — the homepage's "125 million" figure is the outlier and
appears to be stale copy. Elicit calls itself "the most accurate AI product for scientific
research" ([elicit.com](https://elicit.com)).

**Company background (Observed).** Elicit began inside **Ought**, an AI-safety-adjacent
nonprofit research lab founded in 2017 by Andreas Stuhlmüller (ex-Stanford computation and
cognition lab), whose founding mission was described as "scaling up good reasoning" using
machine learning ([ought.org/elicit](https://ought.org/elicit)). Elicit started as a research
project inside Ought in 2021 and was spun out and incorporated as a **Public Benefit
Corporation** in 2023, raising $9M
([elicit.com/blog/elicit-raises-9-million-and-becomes-a-public-benefit-corporation](https://elicit.com/blog/elicit-raises-9-million-and-becomes-a-public-benefit-corporation);
[techcrunch.com](https://techcrunch.com/2023/09/25/elicit-is-building-a-tool-to-automate-scientific-literature-review/)).
The PBC framing and the "scale up good reasoning" mission language recur throughout the
product's tone — Elicit markets itself as much as an epistemics project as a SaaS tool.

**Positioning summary (Inference).** Elicit positions itself not as a search engine or a
general chatbot, but as an evidence-synthesis *system of record* — a tool whose core value
proposition is traceability and rigor (every claim sentence-cited back to a source) rather
than raw generation speed or fluency. This differentiates it explicitly from
general-purpose LLM chat products.

---

## 2. Audience & Messaging

**Observed.** The homepage claims "over 5 million researchers across academia and industry"
([elicit.com](https://elicit.com)), while the older Ought/company-history page cites "over
200,000 researchers... every month" ([ought.org/elicit](https://ought.org/elicit)) — these are
plainly different metrics from different points in time (all-time signups vs. monthly active),
not necessarily contradictory, but the site does not reconcile them for a reader.

Named industry verticals on the homepage: **pharmaceuticals, medical devices, policy,
consumer goods, industrials, and software/technology** ([elicit.com](https://elicit.com)).
Named customer types include academic labs at Harvard, MIT, and Stanford, and companies such
as Genentech, Novartis, and OpenAI ([ought.org/elicit](https://ought.org/elicit)).

Pricing-tier descriptions double as audience segmentation: Basic is "for casual exploration,"
Pro is "for systematic reviews," Scale is "for collaboration," Enterprise is "for companies &
schools" ([elicit.com/pricing](https://elicit.com/pricing)) — a clean self-selection ladder
from individual/casual user through methodical solo researcher through team through
institution.

**Pain point framed (Observed):** the systematic-review page claims Elicit saves "up to 80%"
of the time a systematic review normally takes
([elicit.com/solutions/systematic-review](https://elicit.com/solutions/systematic-review)).
The implicit pain point across the whole site is that manually finding, screening, and
extracting data from dozens or hundreds of papers is slow, error-prone, and hard to audit.

**Inference:** Elicit's core audience is not casual students but people who must produce a
*defensible, auditable* research artifact — PhD candidates doing literature reviews,
industry R&D/regulatory teams doing due diligence, policy researchers — i.e., users for whom
"can I show my work" matters as much as the answer itself.

---

## 3. UX & User Journey

**Observed — sign-up:** Users sign up via email or Google OAuth from the homepage "Sign up"
CTA ([elicit.com](https://elicit.com); corroborated by independent reviews, e.g.
[unite.ai/elicit-ai-review](https://www.unite.ai/elicit-ai-review/)).

**Observed — first-touch:** After account creation, the user lands on what one independent
reviewer described as "an empty window where you can ask a research question to automatically
generate a structured research report" — onboarding is described as deliberately minimal, with
"little onboarding fluff" and no gamified progress tracking; the workflow is summarized as
"search, extract, export"
([fahimai.com/how-to-use-elicit](https://www.fahimai.com/how-to-use-elicit); search-aggregated
independent reviews).

**Observed — core interaction loop:** From the homepage, users choose among tools (Find
Papers, Research Report, Systematic Review, Extract Data, Chat with Papers, Research Agent);
queries are issued as natural-language questions; results render as structured tables with
one-line summaries, DOIs, and inline clickable citations
([unite.ai/elicit-ai-review](https://www.unite.ai/elicit-ai-review/)). A persistent sidebar
exposes "Paper Chat" so a user can query a specific document without leaving the results view
(same source).

**Observed — latency, as experienced by an independent reviewer:** a Research Report was
generated "within seconds"; Paper Chat comparative answers across multiple studies took "about
one minute" ([unite.ai/elicit-ai-review](https://www.unite.ai/elicit-ai-review/)). This is the
closest available data point to real single-query latency; Elicit's own sites do not publish
latency SLAs.

**Observed — help-center decision framework:** Elicit's own support docs frame tool choice as
depending on "what stage your research is in, how granularly you want to control and interact
with the results, and what output you're looking for"
([support.elicit.com/en/articles/1418881](https://support.elicit.com/en/articles/1418881)),
i.e. the product deliberately exposes multiple distinct destinations/tools rather than one
unified chat surface (see §14 for the UX cost of this).

**Inference:** the product's UX center of gravity is the *table*, not the chat bubble. Even
"chat with papers" ultimately routes into structured, exportable tabular or report artifacts.
This is a meaningfully different interaction paradigm from a conversational assistant.

---

## 4. Terminology & Tone of Voice

**Observed vocabulary**, drawn consistently across homepage, blog, and docs: "evidence-based,"
"systematic review," "screening" (title/abstract screening, full-text screening),
"extraction"/"data extraction," "workflows," "sessions," "artifacts," "Research Agent,"
"autonomous research engines," "factored cognition" (breaking research into discrete,
independently verifiable steps — [elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines)),
"sentence-level citations," "supporting quotes," "PRISMA," "recall," "sensitivity,"
"corpus."

**Tone (Inference from the above + homepage copy):** authoritative and precision-oriented
rather than casual; leans on scientific/statistical vocabulary (recall, sensitivity, accuracy
percentages) as a rhetorical device to build trust; closes with aspirational framing about AI's
potential to accelerate human knowledge. It reads as written *for* researchers, in researchers'
own register — a deliberate choice to speak the audience's technical dialect rather than
simplify it for a lay reader.

**Notable framing device (Observed):** the Research Agent is described as running on a
"proprietary harness trained to avoid reasoning mistakes and weigh tradeoffs for hard
decisions in science," with "integrated reasoning guidance and process verification" and
"transparency by default"
([elicit.com/blog/introducing-elicit-research-agent](https://elicit.com/blog/introducing-elicit-research-agent)).
Elicit talks about its own reliability mechanisms openly and specifically (unlike Eulen's
voice constraints, which forbid this) — this is a deliberate trust-building strategy for a
scientific-research audience that Eulen's absolute no-internal-disclosure rule would preclude
copying verbatim.

---

## 5. Features, Capabilities & Tools

Per Elicit's own help-center tool guide
([support.elicit.com/en/articles/1418881](https://support.elicit.com/en/articles/1418881)),
the product is organized as **six distinct tools/workflows**, each with different plan gating
and capacity limits (Observed, same source unless noted):

1. **Find Papers** — semantic natural-language search over 138M+ papers, available on all
   plans; loads up to 100 results per query; positioned as the entry-point tool.
2. **Research Report** — user enters a research question, Elicit auto-generates a full cited
   report; available on all plans; exportable as PDF/Word.
3. **Systematic Review** — Pro/Scale/Enterprise only; a guided, five-phase workflow:
   (1) protocol refinement — refining research questions and search strategies; (2) source
   gathering — combining PubMed, ClinicalTrials.gov, and Elicit's own corpus; (3) paper
   screening — up to 40,000 papers, with AI-autosuggested screening criteria and support for
   "dual review" (two humans plus AI, or AI as a second reviewer); (4) data extraction; (5)
   evidence synthesis — a report with PRISMA flow diagrams, summary tables, and search
   strategy documentation
   ([elicit.com/solutions/systematic-review](https://elicit.com/solutions/systematic-review)).
   Screening capacity scales by tier: Pro 5,000 papers, Scale 20,000, Enterprise custom (per
   the help-center tool guide) — note this conflicts slightly with the pricing page's separate
   "Workflow paper screening" row (Pro 5,000 / Scale unlimited / Enterprise 40,000 papers,
   [elicit.com/pricing](https://elicit.com/pricing)); the two pages are not perfectly
   reconciled, so treat exact screening caps as approximate.
4. **Extract Data** — upload PDFs directly to build an analyzable data-extraction table (up to
   50 papers per table on paid plans); the user adds table "columns" by asking a plain-English
   question per column (e.g., "What was the sample size?"), and Elicit populates every row,
   always showing the **supporting quote** from the source text next to each extracted cell
   ([support.elicit.com/en/articles/1418881](https://support.elicit.com/en/articles/1418881);
   corroborated by [intuitionlabs.ai](https://intuitionlabs.ai/articles/elicit-data-extraction-clinical-papers)).
   Column count is plan-gated: 20 (Pro) / 30 (Scale) / 40 (Enterprise)
   ([elicit.com/pricing](https://elicit.com/pricing)).
5. **Chat with Papers** — conversational Q&A scoped to a selected set of documents; capacity
   is 4 papers on the free Basic plan, 8 papers on paid plans.
6. **Research Agent** (sessions) — the most autonomous tool; available on all plans but with
   usage tiers. Four **pre-built workflow types**: competitive landscapes (compare
   products/companies/therapeutic approaches), research landscapes (map a field's scope,
   active researchers, trajectory), clinical trial analyses (compare trial designs, endpoints,
   outcomes), and topic exploration (open-ended, iterative)
   ([elicit.com/blog/introducing-research-agent-workflows](https://elicit.com/blog/introducing-research-agent-workflows)).
   The agent begins with a **clarifying dialogue** (asks about source prioritization, output
   structure, question boundaries) before executing; it then searches, evaluates, and
   synthesizes into the requested output, and the user can continue chatting with the agent
   afterward to ask follow-up questions, request modifications, or spin up new analyses from
   the same session (same source). Data sources reach beyond the academic corpus: clinical
   trials, regulatory documents, patents, structured biology databases, press releases,
   product labels, and the broader open web
   ([elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines)).
   A newer, higher-rigor variant, the standalone **"Elicit Research Agent"** product (launched
   as a distinct offering per the changelog, roughly August 2026), is explicitly aimed at
   "high-stakes decisions" and runs on what Elicit calls a "proprietary harness trained to
   avoid reasoning mistakes and weigh tradeoffs for hard decisions in science," benchmarked on
   a proprietary evaluation called **BioDecisionBench**
   ([elicit.com/blog/introducing-elicit-research-agent](https://elicit.com/blog/introducing-elicit-research-agent)).
   On that benchmark Elicit reports "76.7% coverage... vs. 68.8% for Claude Opus 5 Max" (same
   source) — note this is Elicit's own benchmark, run and reported by Elicit, and should be
   read as a marketing claim, not independently verified.

**Other capabilities (Observed):**

- **Library** — saved-paper organization; imports from Zotero, EndNote, and Mendeley
  are supported; notably, **the library itself cannot be exported** at the time of research
  (only individual tool outputs can be exported) —
  ([support.elicit.com/en/articles/14758189-export-your-data-from-elicit](https://support.elicit.com/en/articles/14758189-export-your-data-from-elicit)).
- **Research Alerts** — personalized notifications for new matching publications; 10
  personalized alerts on Pro, unlimited on Scale/Enterprise
  ([elicit.com/pricing](https://elicit.com/pricing)).
- **Figure extraction** — pulling data out of figures/charts in papers, not just text/tables;
  gated to Scale and Enterprise only (No on Basic/Pro) ([elicit.com/pricing](https://elicit.com/pricing)).
- **Real-time collaboration** and **admin panel/seat management** — Scale and Enterprise only.
- **Enterprise security** (SSO/SAML/2FA) — Enterprise only.
- **API + MCP server** — see §7/§8 below.

---

## 6. AI / Model Capabilities

**Observed — no single disclosed core model.** Neither the homepage, pricing page, nor
feature pages name a specific foundation model as "the" model behind Elicit. However, two
separate primary sources reveal Elicit is **multi-model / model-agnostic under the hood**:

- The SOC 2 announcement states Elicit "do[es] not train on Enterprise user data" and requires
  "third-party providers (**OpenAI**)" to follow the same restriction
  ([elicit.com/blog/elicit-achieves-soc-2](https://elicit.com/blog/elicit-achieves-soc-2)) —
  confirming OpenAI models are used as an underlying provider for at least some functionality.
- The product changelog records a **November 27, 2025** update: "Claude Opus 4.5 model
  integration with faster, more narrative reports"
  ([support.elicit.com/en/articles/14823097-changelog](https://support.elicit.com/en/articles/14823097-changelog)) —
  confirming Anthropic models are also used, at least for report generation.

**Inference:** Elicit is a **model-orchestration layer**, not a single fine-tuned model — it
routes different sub-tasks (search/ranking, extraction, report writing, agentic reasoning) to
whichever commercial LLM provider suits that sub-task, and swaps/upgrades providers over time
as better models ship. This is architecturally the mirror image of Eulen, which ships a
single model served by a managed provider and presents no model selector at all
(`AIMWARE_CONCEPT.md` §4.1, §4.2.1) — worth noting as a structural difference, not a
flaw in either design.

**Accuracy / hallucination-mitigation claims (Observed, all from
[elicit.com](https://elicit.com) and
[elicit.com/solutions/systematic-review](https://elicit.com/solutions/systematic-review)):**

| Claimed metric | Elicit's stated value |
|---|---|
| Search recall (vs. 994 Cochrane reviews) | 95% |
| Abstract screening sensitivity | 97% (homepage) / 96.9% (cited in independent commentary) |
| Full-text screening sensitivity | 99% |
| Data extraction accuracy | 96% (general) / 99.4% (case study) / 99.5% sensitivity, 0 false negatives (case study) |
| Simultaneous data points processed | up to 20,000 |

Elicit's core hallucination-mitigation mechanism, as described in its own docs, is **universal
sentence-level citation**: every extracted claim is paired with the literal source quote it was
drawn from, so a user can verify the claim against the original text without leaving the
table/report ([elicit.com](https://elicit.com); [support.elicit.com](https://support.elicit.com)).
Elicit's own documentation also candidly acknowledges a limitation: the tool "can miss the
nuance of a paper or misunderstand what a number refers to" (per independent review synthesis
citing Elicit's docs).

**Independent verification (Observed, important counter-evidence):** A peer-reviewed 2025
study in *Cochrane Evidence Synthesis and Methods* — "Comparison of Elicit AI and Traditional
Literature Searching in Evidence Syntheses Using Four Case Studies," Lau et al., 2025
([onlinelibrary.wiley.com/doi/full/10.1002/cesm.70050](https://onlinelibrary.wiley.com/doi/full/10.1002/cesm.70050);
[pubmed.ncbi.nlm.nih.gov/41035533](https://pubmed.ncbi.nlm.nih.gov/41035533/)) — found Elicit's
real-world search **sensitivity averaged only 39.5% (range 25.5–69.2%)** across four
independent systematic-review case studies, versus 94.5% (91.1–98.0%) for the original human
reviews it was compared against, and in one case study sensitivity was as low as 27.6% with
42.1% precision. The study's conclusion: Elicit "currently cannot be used as a one-stop shop"
for comprehensive systematic-review literature searches. **This is a substantial gap between
Elicit's own benchmark claims (95%+ recall against Cochrane reviews it selected) and an
independent researcher's real-world replication (~40% sensitivity)** — the two figures are not
measuring identical things (Elicit benchmarks against Cochrane's own review corpus; the
independent study replicated real search strategies from scratch), but the size of the gap is
the single most important reliability caveat found in this research. Elicit does **not**
attempt risk-of-bias or methodological-rigor assessment of papers at all (per the same
independent commentary) — it explicitly leaves that judgment to the human researcher.

---

## 7. Search, Discovery, Retrieval & Source Infrastructure

**Observed — corpus:** "Over 138 million papers" is the figure used consistently across
pricing, API docs, and blog copy (the homepage's "125 million" appears to be stale). The
corpus is drawn from **Semantic Scholar and other sources, both open-access and closed-access**
(per independent synthesis of Elicit's own materials,
[iatrox.com](https://www.iatrox.com/blog/best-ai-tools-medical-research-2026-elicit-consensus-semantic-scholar-perplexity)) —
Elicit's own first-party pages do not explicitly name Semantic Scholar as a backing corpus
provider anywhere this research directly fetched; this attribution should be treated as
**probable but not confirmed by a primary Elicit source** within the pages retrieved.
**PubMed** and **ClinicalTrials.gov** are explicitly named as combined sources for the
Systematic Review workflow specifically
([elicit.com/solutions/systematic-review](https://elicit.com/solutions/systematic-review)).
Clinical trial data covers **545,000 clinical trials** with claimed "real-time updates," while
the paper corpus is updated weekly (same source).

**Observed — search modes:** the API documentation confirms two selectable search modes —
`semantic` (default) and `keyword` — plus a `corpus` parameter selectable among `elicit`
(default), `pubmed`, or `clinical_trials`
([docs.elicit.com](https://docs.elicit.com/)). Results are filterable by publication year,
journal quartile, study type, and **retracted papers are excluded by default**
(per WebSearch synthesis of the API/MCP announcement,
[elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines)).

**Observed — competitive claim:** Elicit states it "had the best search results (paper
recall) when compared against four of the most popular search tools on the BioASQ benchmark"
(same source) — again, an Elicit-run benchmark, not independently verified within this
research.

**Full-text vs. abstract-only (Inference, drawn from the extraction-tool description):**
Elicit distinguishes behavior by document access: the Extract Data tool explicitly works from
uploaded full-text PDFs, and the Systematic Review's full-text screening stage is a distinct
phase from abstract screening (97%/96.9% vs 99% sensitivity claims differ by stage) — this
implies Elicit's default paper-search results operate over abstracts/metadata primarily, with
full-text analysis reserved for documents the user has explicitly uploaded or that the
Systematic Review/Extract workflows can access through licensed or open-access full text. No
page directly states what fraction of the 138M corpus offers full-text access versus
abstract-only.

**Citation/evidence surfacing (Observed):** every extracted or cited claim across Find Papers,
Extract Data, Chat with Papers, and Research Reports is paired with a **supporting quote**
(the literal source sentence) and, in Systematic Review, exclusions are logged with
"exclusion reasons, per-criterion scores, and supporting quotes"
([elicit.com/solutions/systematic-review](https://elicit.com/solutions/systematic-review)).
This quote-anchoring is Elicit's primary trust/verification mechanism across the whole product.

---

## 8. Integrations & External Sources

**Observed:**

- **Reference managers:** Import from **Zotero, EndNote, and Mendeley** into the Library
  ([support.elicit.com/en/articles/649473](https://support.elicit.com/en/articles/649473);
  [support.elicit.com/en/articles/14744239-import-papers-from-zotero](https://support.elicit.com/en/articles/14744239-import-papers-from-zotero)).
  Export flows the other direction as `.bib` or `.ris` files, which a user then imports into
  Zotero/Mendeley/EndNote to get formatted bibliographies in a target citation style (AMA, MLA,
  etc.) — Elicit itself does not generate arbitrary citation styles natively; it delegates that
  to the external reference manager
  ([support.elicit.com/en/articles/14758189-export-your-data-from-elicit](https://support.elicit.com/en/articles/14758189-export-your-data-from-elicit)).
- **API** — REST API at `https://elicit.com/api/v2`, Bearer-token authenticated
  (`elk_live_...` keys managed at elicit.com/settings), available on Pro and higher plans
  ([docs.elicit.com](https://docs.elicit.com/)). Endpoints cover paper/trial search, automated
  report generation (with polling), full systematic-review pipelines (search → screening →
  extraction → report, each stage independently configurable with explicit or AI-generated
  criteria), session management (list/resume/share sessions), and a usage-check endpoint.
  Global rate limit: **100 requests/minute per IP across all endpoints and all plans**,
  429 + 5-minute IP block on excess (same source). Plan-gated result caps differ (Pro 300
  results/search, Scale 500, Enterprise 10,000).
- **MCP server** — `https://elicit.com/api/mcp`, OAuth 2.0 authenticated, installable into
  Claude Desktop, Claude Code, ChatGPT, Copilot, Gemini, and any MCP-compatible client (e.g.
  `claude mcp add --transport http elicit https://elicit.com/api/mcp`) — all API functionality
  is mirrored via MCP tool calls
  ([elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines);
  corroborated by Elicit's own social announcement referencing "Agents hallucinate when they
  don't have access to the right evidence... they search 138M+ papers and cite instead of
  guess"). This MCP surface is architecturally the closest public analog to how **Eulen would
  invoke Elicit natively** — it is explicitly designed for third-party agents to call into
  Elicit as a tool rather than as a destination site.
- **Data-source extraction breadth** — pricing page lists "Data source extraction" counts of
  135 (Pro), 200 (Scale), and custom (Enterprise) — the page does not define what a "data
  source" unit means beyond papers/trials already counted elsewhere; treat this figure as
  under-specified.

**Real-world integration case studies (Observed, from the API/MCP blog post):** a venture fund
automating research delivered as audio briefings; an investment firm cutting due-diligence
time from two weeks to hours per asset; a healthcare agency automating pharma pitch prep
(claimed ~80% time savings); a PhD student's agent auto-citing claims while drafting.

---

## 9. Artifacts & Outputs

**Observed export formats, by tool**
([support.elicit.com/en/articles/14758189-export-your-data-from-elicit](https://support.elicit.com/en/articles/14758189-export-your-data-from-elicit)):

| Tool | Export formats | Plan requirement |
|---|---|---|
| Research Reports | PDF, Word (.docx) | All plans |
| Find Papers tables | CSV, Excel, RIS, BIB | Elicit Plus+ (paid) |
| Paper Chat tables | CSV, Excel, RIS, BIB | Elicit Plus+ (paid) |
| Systematic Review tables | CSV, Excel, RIS, BIB | Pro/Team/Scale/Enterprise |

Exported tables retain any custom columns the user added (same source). Via the API, completed
reports/reviews additionally expose presigned download URLs (7-day expiry) for `pdfUrl`,
`docxUrl`, `txtUrl`, `bibUrl`, and `risUrl` ([docs.elicit.com](https://docs.elicit.com/)); the
Systematic Review API additionally supports CSV/XLSX exports
([elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines)).

**Key limitation (Observed):** "Elicit's library cannot be exported at this time" — a
significant data-portability gap; a user can export any individual tool's *output* but not
their saved paper collection as a whole
([support.elicit.com/en/articles/14758189-export-your-data-from-elicit](https://support.elicit.com/en/articles/14758189-export-your-data-from-elicit)).

**Report sharing (Observed):** the API exposes session-sharing endpoints (create/list/revoke
read-only shares) and reports can be set to private, view-only, searchable, or collaborative
visibility ([elicit.com/blog/elicit-achieves-soc-2](https://elicit.com/blog/elicit-achieves-soc-2);
[docs.elicit.com](https://docs.elicit.com/)).

---

## 10. Pricing & Plans

**Observed**, from [elicit.com/pricing](https://elicit.com/pricing):

| Tier | Price | Positioning | Key inclusions | Key gates |
|---|---|---|---|---|
| **Basic** | $0 | "For casual exploration" | Unlimited paper search (138M+), unlimited summaries, unlimited Chat with Papers (4-paper cap), limited Research Agent/Reports/Systematic Reviews | No workflow screening, no table-column extraction, no API, no figure extraction, no collaboration |
| **Pro** | $49/mo ($588/yr, billed annually at ~35% discount) | "For systematic reviews" | Standard Research Agent/Reports/Reviews, 5,000-paper workflow screening, 20 table columns, 135 data-source extraction, 10 personalized alerts, API access | No figure extraction, no real-time collaboration, no admin panel, no SSO |
| **Scale** | $169/mo ($2,028/yr, ~39% annual discount) | "For collaboration" | 5x standard Agent/Reports/Reviews, unlimited workflow screening, 30 table columns, 200 data-source extraction, figure extraction, unlimited alerts, real-time collaboration, admin panel, API access | No SSO/SAML/2FA, no dedicated support |
| **Enterprise** | Custom (contact sales) | "For companies & schools" | Custom Agent/Reports/Reviews, 40,000-paper workflow screening, 40 table columns, custom data-source extraction, figure extraction, unlimited alerts, real-time collaboration, admin panel, **SSO/SAML/2FA**, dedicated support, unlimited API | — |

No explicit free-trial-length, student-discount, or numeric monthly-credit/query-cap
disclosures were found on the pricing page itself — those FAQ sections were either absent or
not surfaced in the fetched content ([elicit.com/pricing](https://elicit.com/pricing)).
Separately, the API documentation gives its own plan-differentiated caps (Pro 300
results/search, Scale 500, Enterprise 10,000; systematic-review column caps of 20/30/40 that
match the main pricing page) — [docs.elicit.com](https://docs.elicit.com/).

---

## 11. Free vs Paid Limitations

**Observed:**

- **Chat with Papers** is capped at **4 papers simultaneously on Basic (free)** vs. **8 on
  paid plans** ([support.elicit.com/en/articles/1418881](https://support.elicit.com/en/articles/1418881)).
- **Workflow paper screening** (the Systematic Review's bulk screening step) is entirely
  unavailable on Basic — it requires Pro or above ([elicit.com/pricing](https://elicit.com/pricing)).
- **Table-column data extraction** requires Pro or above (Basic has no column-extraction
  capability at all — "N/A" on the pricing table).
- **Research Agent, Research Reports, and Systematic Reviews** are available on every tier
  including Basic, but explicitly "Limited" in scope/volume on Basic versus "Standard" on Pro
  and "5x Standard" on Scale — the free tier is a genuine (if constrained) preview of every
  headline capability rather than a fully separate stripped-down product.
- **Figure extraction, real-time collaboration, admin/seat management** require Scale or
  above; **enterprise-grade security (SSO/SAML/2FA)** requires Enterprise specifically.
- **API/MCP access** requires Pro or above — the free tier has no programmatic access at all.
- No numeric daily/monthly query cap for Basic was found in any fetched page — capacity limits
  are expressed as feature-availability gates (paper counts per workflow, table-column counts,
  simultaneous-paper counts) rather than a single unified credit or request quota. This is a
  structurally different limiting model than Eulen's dual rolling-window (5h/5d) credit-pool
  design.

---

## 12. Conversion / Purchase Strategy

**Inference**, synthesized from the pricing/tier structure and feature gating described above
(no explicit "upgrade nudge" copy or in-product upsell messaging was directly observed in the
pages fetched):

- The free (Basic) tier is engineered to let a user experience **every** major workflow
  (Research Agent, Reports, Systematic Review) at least once, just at reduced volume/scope —
  this is a "taste every feature, then hit a wall" strategy rather than a "some features are
  entirely locked" strategy. It lets a prospective user validate product fit end-to-end before
  paying.
- The **name/description pairing of each tier with a specific research pattern** ("for casual
  exploration" → "for systematic reviews" → "for collaboration" → "for companies & schools")
  functions as a self-qualification funnel: a user reads their own workflow need directly off
  the pricing page and picks the matching tier without needing a feature-by-feature comparison.
- **Annual billing carries a steep discount (35% Pro, 39% Scale)**, a fairly standard SaaS
  lever to convert monthly trialists into annual commitments once they've validated ongoing use.
- **API/MCP access gated behind Pro** is a meaningful conversion lever specifically for
  developer/agent-building users — anyone wanting to embed Elicit into another tool (as Eulen
  intends to) must be at minimum a Pro subscriber; there is no free-tier API path.
- **Enterprise is reached exclusively through "Talk to Sales,"** not self-serve checkout —
  standard high-touch B2B motion, reinforced by dedicated security/compliance messaging
  (SOC 2 report available "under NDA," dedicated single-tenant AWS clusters) aimed at
  procurement teams rather than individual purchasers.

---

## 13. What's Effective

**Inference**, grounded in the observed facts above:

- **Universal quote-anchored citation** (§6, §7) is Elicit's strongest and most consistently
  applied design pattern — every table cell, chat answer, and report claim is traceable to a
  literal source sentence. This is a genuinely strong trust mechanism, independent of whether
  the underlying extraction is itself accurate (see §6's Cochrane counter-evidence) — it at
  least makes verification *possible* and fast, shifting the user's job from "re-derive the
  answer" to "spot-check the quote."
- **Tiered tool complexity matched to research maturity** (Find Papers → Research Report →
  Systematic Review → Research Agent) lets a casual user and a rigorous systematic-reviewer
  coexist on the same product without either being underserved — the product doesn't force a
  single UX onto radically different use cases.
- **The MCP server as a first-class distribution channel** (§8) is a forward-looking move —
  rather than only competing for direct traffic to elicit.com, Elicit is positioning itself as
  infrastructure other AI products call into. This is precisely the role it plays for Eulen,
  and Elicit's own "agents hallucinate when they don't have the right evidence... they cite
  instead of guess" framing is a clean, reusable mental model (not verbatim language, given
  VOICE's constraints) for why a routing layer would invoke it conditionally rather than
  always.
- **Reference-manager round-tripping** (import from Zotero/EndNote/Mendeley, export to
  `.bib`/`.ris`) meets researchers where their existing tooling already lives rather than
  trying to replace it.
- **PRISMA-aligned systematic-review output** (flow diagrams, exclusion logs with
  per-criterion scores) speaks directly and specifically to the audit/compliance need of
  academic and regulatory reviewers — a narrow but very well-served niche.

---

## 14. What's Weak, Confusing, or Overcomplicated

**Observed and inferred:**

- **The single largest reliability concern found in this research is the gap between Elicit's
  own benchmark claims and independent replication.** Elicit's marketing states ~95-97%
  recall/sensitivity against Cochrane reviews; an independent peer-reviewed 2025 study found
  real-world sensitivity averaging only ~39.5% across four case studies, concluding Elicit
  "cannot be used as a one-stop shop" for comprehensive search
  ([onlinelibrary.wiley.com/doi/full/10.1002/cesm.70050](https://onlinelibrary.wiley.com/doi/full/10.1002/cesm.70050)).
  Whatever the methodological reasons for the gap, a product whose core promise is
  evidence-completeness has a credibility problem when independent researchers can't replicate
  the headline numbers in ordinary use.
- **Six separate tools/destinations rather than one unified surface** (§3, §5) is a real UX
  cost — Elicit's own help center has to publish a "which tool should I use?" decision guide,
  which is itself a signal the product's information architecture asks the user to do routing
  work a well-designed single assistant could do automatically. One independent reviewer
  explicitly noted "navigation can confuse some users despite simplified design"
  ([unite.ai/elicit-ai-review](https://www.unite.ai/elicit-ai-review/)).
- **The library cannot be exported** (§9) — a meaningful data-portability and lock-in concern
  for a product whose customer base (academic/regulatory researchers) is unusually sensitive
  to vendor lock-in and long-term data ownership.
- **Inconsistent numbers across the site** — "125 million" (homepage) vs "138 million"
  (pricing/docs/blog) papers; "5 million researchers" (homepage) vs "200,000 researchers/month"
  (Ought's company page); Systematic Review screening caps differ slightly between the
  help-center tool guide and the pricing page. None of these are large discrepancies
  individually, but their accumulation suggests marketing copy across pages isn't tightly
  synchronized — a caution for how confidently Eulen should reuse any single Elicit-stated
  number without cross-checking it.
- **No disclosed core model** and only fragmentary evidence of the actual model mix (OpenAI +
  Anthropic, confirmed only via a security blog post and a changelog entry respectively, not a
  dedicated "how it works" page) — for a product whose entire value proposition is
  trustworthiness/rigor, being vague about which models power which stage is a tension with
  its own positioning.
- **English-only scholarly corpus emphasis** — one independent reviewer noted Elicit "primarily
  supports English-language scholarly content" ([unite.ai/elicit-ai-review](https://www.unite.ai/elicit-ai-review/)).
  No first-party page directly confirms or denies non-English corpus coverage; this should be
  treated as an unverified independent observation, but if accurate it is directly relevant to
  Eulen's bilingual (English/Arabic) design — Elicit's underlying literature corpus should not
  be assumed to have meaningful Arabic-language academic coverage.
- **No risk-of-bias / methodological-quality assessment** — Elicit explicitly does not judge
  whether a paper's methodology is sound, leaving that entirely to the human (per independent
  commentary synthesizing Elicit's own docs) — a deliberate and reasonable scope boundary, but
  one that could be misread by a first-time user as a completeness guarantee it doesn't make.

---

## 15. Ideas Relevant to Eulen

Each idea below is tied to a specific Eulen design question named in the assignment brief.

1. **Elicit-as-native-tool inside Eulen's chat UX (the assignment's core question).** Elicit's
   own MCP server (§8) is built for exactly this pattern: an external agent calls into Elicit
   as a tool, receives structured, cited results, and continues its own conversation without
   sending the user to elicit.com. Concretely, this means Eulen's routing layer should treat an
   Elicit invocation as **producing an artifact (a cited answer/table) that gets woven back into
   the chat turn**, not as a hyperlink or hand-off to a separate destination — mirroring how
   Elicit's own Research Agent embeds Paper Chat inline rather than forcing a page change. Given
   Elicit's real single-query latency data point (§3: seconds for a report, ~1 minute for
   cross-paper comparison), **Eulen's routing/classification step (concept §4.3) needs a
   loading/thinking-state UX for the seconds-to-a-minute window** where Elicit is actively
   retrieving — a plain spinner would undersell the "grounded search happening" nature of the
   wait, whereas even a compressed version of the "reasoning guidance and process verification"
   Elicit itself surfaces (§4) could reduce perceived latency without disclosing internal
   architecture (VOICE's no-disclosure rule permits showing *that* grounded research is
   happening, just not naming Elicit or describing how retrieval works).
2. **Quote-anchored citation as the default trust primitive for the RAG/citation UX.** Elicit's
   single most effective, consistently-applied pattern (§13) is pairing every generated claim
   with the literal source sentence it came from. This is directly reusable for how Eulen
   surfaces Elicit-sourced claims in chat: any answer grounded by an Elicit call should carry
   an inline, inspectable source quote, not just a citation number — closing the trust gap that
   a bare footnote leaves open, especially given §6's finding that Elicit's own accuracy claims
   don't fully hold up under independent scrutiny. If the underlying retrieval is imperfect,
   *visible* verifiability becomes even more important, not less.
3. **The Cochrane sensitivity gap (§6, §14) is a load-bearing caution for Eulen's routing
   design, not just a critique of Elicit.** Since Elicit is invoked "conditionally, only on
   turns a routing/classification step determines need grounded retrieval" (concept §4.3), and
   since independently-measured real-world recall can fall far short of headline benchmarks,
   Eulen's routing logic and any user-facing framing should avoid implying that an
   Elicit-grounded answer is exhaustive or guaranteed-complete — the honest posture, consistent
   with both the observed evidence and VOICE's "experience claims only" principle, is
   presenting Elicit-sourced answers as *well-evidenced*, never as *comprehensive*.
4. **One unified conversational surface avoids Elicit's own admitted weakness.** Elicit's
   biggest UX friction (§14) is that it ships six separate tools and needs a help-center guide
   to tell users which to open. Eulen's single chat interface, with tool invocation happening
   silently via routing rather than requiring the user to pick a "mode," is already structurally
   immune to this failure — worth treating as a validated reason *not* to expose a
   user-facing "which retrieval mode do you want" toggle, reinforcing that Elicit invocation
   should stay invisible infrastructure exactly as concept §4.3 specifies.
5. **Multi-model orchestration as precedent, contrasted with Eulen's single-model
   commitment.** Elicit routes different sub-tasks across OpenAI and Anthropic models (§6) —
   evidence that a production research-assistant product can credibly run on a
   heterogeneous model stack. This is *not* a reason to revisit Eulen's single-model decision
   (shipping as one model with no model picker is `[DECIDED]`, `AIMWARE_CONCEPT.md` §4.1), but
   it does suggest
   that when Eulen's routing layer calls the *external* Elicit tool, it is explicitly calling
   into a system that is itself multi-model — a useful mental model for setting latency and
   consistency-of-tone expectations for that specific tool call, versus Eulen's own
   conversational turns.
6. **Reference-manager round-tripping is a concrete, scoped idea for Eulen's artifact/output
   design**, if and when Eulen produces citation-backed research artifacts: supporting
   `.bib`/`.ris` export (§9) is a low-cost, high-goodwill feature for an academic audience
   already invested in Zotero/EndNote/Mendeley workflows — Jordanian/Levantine university
   students and academics are exactly the population likely to already have such tooling.
7. **The reasoning-temperature toggle question, viewed through Elicit's "Smartest mode" /
   BioDecisionBench framing (§5, §6):** Elicit's newer Research Agent variant benchmarks a
   higher-rigor configuration against a faster default — evidence that research-assistant
   products in this space are already differentiating "fast, good-enough" output from "slower,
   more rigorous" output as a user-facing axis. This is a validation point (not a new idea) for
   Eulen's existing Low/Medium/High reasoning-temperature toggle (concept §4.1): the market
   already treats "how much rigor to spend" as something users should control per-query, which
   supports keeping that toggle prominent and legible, while continuing to keep it
   architecturally decoupled from tool availability (concept §4.1's explicit requirement) —
   Elicit does not describe temperature/rigor mode as gating which sources or tools are
   available, only how much verification effort is spent, which is the same decoupling
   principle Eulen's concept already mandates.
8. **Free-tier "taste everything, capped in volume" beats "some things fully locked" for
   onboarding validation (§12), relevant to Eulen's Idle-tier design** — though Eulen's tiering
   is already [DECIDED]/[BEST-JUDGMENT] at the plan-name and price level, Elicit's specific
   *mechanism* (every headline capability present but volume-capped, rather than entire
   capabilities hidden behind a paywall) is a concrete pattern for how Eulen's [BEST-JUDGMENT]
   per-tier feature matrix could let Idle-tier users experience web search, Elicit-backed
   answers, and memory at reduced volume rather than gating any of them entirely off — worth
   surfacing to the founders as a reference pattern, not a decision made on their behalf.

---

## 16. Sources

- https://elicit.com (homepage)
- https://elicit.com/pricing
- https://elicit.com/solutions/systematic-review
- https://elicit.com/blog/introducing-research-agent-workflows
- https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines
- https://elicit.com/blog/introducing-elicit-research-agent
- https://elicit.com/blog/elicit-achieves-soc-2
- https://elicit.com/blog/elicit-raises-9-million-and-becomes-a-public-benefit-corporation
- https://docs.elicit.com/
- https://support.elicit.com/en/articles/1418881 (Getting started: which workflow/tool to use)
- https://support.elicit.com/en/articles/14823097-changelog
- https://support.elicit.com/en/articles/14758189-export-your-data-from-elicit
- https://support.elicit.com/en/articles/649473 (Import papers from Zotero)
- https://support.elicit.com/en/articles/14744239-import-papers-from-zotero
- https://ought.org/elicit
- https://techcrunch.com/2023/09/25/elicit-is-building-a-tool-to-automate-scientific-literature-review/
- https://onlinelibrary.wiley.com/doi/full/10.1002/cesm.70050 (Lau et al. 2025, Cochrane Evidence Synthesis and Methods — independent accuracy study)
- https://pubmed.ncbi.nlm.nih.gov/41035533/ (same study, PubMed listing)
- https://www.unite.ai/elicit-ai-review/ (independent review — UX, latency, pros/cons)
- https://www.fahimai.com/how-to-use-elicit (independent walkthrough — onboarding)
- https://www.iatrox.com/blog/best-ai-tools-medical-research-2026-elicit-consensus-semantic-scholar-perplexity (independent synthesis — corpus sourcing)
- https://intuitionlabs.ai/articles/elicit-data-extraction-clinical-papers (independent synthesis — data extraction workflow)
