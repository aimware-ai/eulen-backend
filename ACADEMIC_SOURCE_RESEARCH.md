# Academic & Scientific Source Research — Eulen Knowledge Layer

**Status:** Source-verified technical research, extending `docs/evaluations/competitors/ELICIT_RESEARCH.md`. Written to
inform Track B (Eulen) backend architecture — specifically the knowledge layer described in
`AIMWARE_CONCEPT.md` §4.4 (Elicit integration) and §4.10 (web search / Firecrawl), and the
citation/grounding UX in `EULEN_UX_BLUEPRINT.md` §6.2 and RAG silo fallback in §12.1.

**Method:** All claims below are sourced via `WebFetch`/`WebSearch` against official API
documentation, official pricing pages, or (where no official page existed or was reachable)
clearly-flagged secondary sources. No live interactive browser automation was used; all
research was stateless. Every factual claim is marked **Observed** (directly sourced, cited)
or **Inference** (this document's own reasoning, or a gap in available documentation) — never
presented as fact without a citation. Where two fetches of the same source disagreed, or a
page could not be reached (several official docs pages returned HTTP 403 or were
JavaScript-rendered and unfetchable), that is stated explicitly as an **unverified/gap** item
rather than silently resolved.

This document does not make architecture decisions. Per `AIMWARE_CONCEPT.md`'s decision-tag
discipline, `[OPEN]` items stay open — this research surfaces facts and options for the
founders' and engineering team's use, it does not pick among them.

---

## Part 1 — Elicit: raw retrieval vs. Elicit's own synthesis layer

**This is the single highest-priority finding in this document**, because it determines
whether Eulen's own model can reason over Elicit-retrieved source material directly, or must
always consume Elicit's own generated synthesis as an intermediate step.

Research method: direct fetches of `https://docs.elicit.com/` (the live API reference), the
machine-readable OpenAPI spec at `https://docs.elicit.com/openapi.json`, `llms.txt`, Elicit's
two API/MCP blog posts, and Elicit's help-center article on paper sourcing.

### 1.1 `POST /search/papers` — verified raw retrieval, no synthesis

**Observed.** Operation description, verbatim from the OpenAPI spec: *"Search Elicit's
database of over 138 million academic papers using natural language queries."*
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).

**Observed — response schema.** `PaperSearchResponse.papers[]`, per paper:
```
elicitId, title, authors[], year, abstract, doi, pmid, venue, citedByCount, urls[]
```
plus a top-level `warnings[]` array
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json); corroborated by
[docs.elicit.com](https://docs.elicit.com/)). No field named `summary`, `answer`,
`synthesis`, or any generated-narrative field exists in this schema — every field is either a
database key, unmodified metadata, or the paper's own abstract text.

**Observed — this is IR ranking, not generation.** The `searchMode` parameter takes
`semantic` (default, embedding-similarity ranking) or `keyword` — standard information-
retrieval terminology, not a generative-completion parameter. Filters (`minYear`, `maxYear`,
`includeKeywords`, `excludeKeywords`, `typeTags`, `hasPdf`, `pubmedOnly`, `retracted`) are all
structural/boolean, not prompt-shaping parameters
([docs.elicit.com](https://docs.elicit.com/)).

**Observed — full text is NOT returned by this endpoint.** Confirmed two independent ways:
(1) the schema has no `fullText` field; (2) Elicit's help center states directly: *"For
full-text analysis, Elicit can access the complete paper if the paper is open access, or if
you have the Elicit Browser Extension and a journal subscription. Without full-text access,
Elicit uses the paper's title and abstract."*
([support.elicit.com/en/articles/14758040-elicit-s-source-for-papers](https://support.elicit.com/en/articles/14758040-elicit-s-source-for-papers)).
That article describes Elicit's product-level behavior, but the API schema independently
confirms `abstract` is the only content field returned per paper via `/search/papers`.

**Verdict for this endpoint: verified raw retrieval, zero synthesis** — the closest thing
Elicit's API has to a pure "give me sources" call, but abstract-only, not full-text.

### 1.2 `POST /search/trials` — verified raw retrieval, no synthesis

**Observed — response schema.** `TrialSearchResponse.trials[]`:
```
nctId, title, summary, url, overallStatus, phase[], studyType, enrollmentCount,
conditions[], interventions[], leadSponsor, startDate, primaryCompletionDate,
completionDate, hasResults, lastUpdatedYear
```
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).

**Inference.** The `summary` field here reads as ClinicalTrials.gov's own trial-registry
summary text (a structural field of the source record), not an Elicit-generated synthesis —
there is no schema or description evidence that Elicit rewrites it, but this is not an
explicit doc statement either; flagged as a minor, non-load-bearing gap.

**Verdict: raw structured metadata, no documented LLM synthesis layer.**

### 1.3 `POST /sessions/reports` — synthesis is unavoidable; no raw-only mode

**Observed.** Operation description: *"Start an asynchronous report generation job. Elicit
will search for relevant papers, screen them for relevance, extract structured data, and
produce a full research report."* ([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).

**Observed — response schema.** On completion:
```
result.title, result.summary, result.reportBody (markdown), result.abstract (markdown)
pdfUrl, docxUrl, txtUrl, bibUrl, risUrl  (all presigned)
```
`reportBody` and `result.abstract` are omitted unless a caller explicitly requests
`?include=reportBody`; `result.summary` and `result.title` are returned by default — and
`summary` is itself Elicit-generated narrative text, with no raw-passage equivalent field.
**Even this endpoint's default (non-full) response is synthesized text, not raw data.** The
search→screen→extract→report pipeline is fixed and non-configurable for this endpoint
specifically — no parameter stops it after the search stage.

**Verdict: no raw-only mode exists on this endpoint. Every response field is either
LLM-generated prose or a link to an LLM-generated document.**

### 1.4 `POST /sessions/systematic-reviews` — the one endpoint where raw and synthesized are cleanly separable

**Observed.** Operation description: *"Start a systematic review. Elicit runs the stages you
configure — searches, abstract screening, fulltext screening, extraction, and a report."*
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)). This is a five-stage
**configurable** pipeline; each stage's request-body property description states plainly
whether that stage is generative:

| Stage | Verbatim property description | Generative? |
|---|---|---|
| `searches` | *"Searches that feed the review pipeline. If omitted or empty, Elicit runs a semantic search using `researchQuestion` as the query."* | **No** — same retrieval mechanism as `/search/papers`; no criteria/judgment language. |
| `abstractScreening` | *"Supply `criteria`, `generate: true`, or both. Omit the field to skip."* | **Yes** — applies natural-language include/exclude judgment, optionally model-generated criteria. |
| `fulltextScreening` | *"Supply `criteria`, `reuseAbstractCriteria: true`, or both. Requires `abstractScreening`."* | **Yes** — same judgment mechanism, applied to full text where available. |
| `extraction` | *"Supply `questions`, `generate`, or both. Omit to skip extraction entirely."* | **Yes** — model reads each paper and answers configured questions; supports free-text or constrained-choice extraction. |
| `generateReport` | *"Generate a full report at the end. Requires `extraction`."* | **Yes** — full narrative synthesis, same as `/sessions/reports`. |

**Observed — this directly answers the core question for this endpoint.** A caller can
configure the review to run `searches` only (omitting `abstractScreening`,
`fulltextScreening`, `extraction`, `generateReport` entirely) and receive back the raw
retrieved paper set with no LLM processing in the response — the `searches` stage description
contains none of the criteria/generation/judgment language every downstream stage's
description does. This matches Elicit's own framing of the pipeline as *"discrete building
blocks for search, screening, extraction, and reporting"*
([elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines](https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines)).

**Observed — response schema per stage.**
```
data.search   → { csv, xlsx }        (presigned export links)
data.screen   → { csv, xlsx }
data.fulltext → { csv, xlsx }
data.extract  → { csv, xlsx }
data.report   → { result: {title, summary, reportBody?, abstract?}, pdf, docx, txt, bib, ris }
```
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).

**Gap — flagged, not guessed at.** The exact column structure of `data.search.csv` (whether
it mirrors `/search/papers`'s fields exactly) and of `data.extract.csv` (whether extracted
answers are paired with a supporting-quote column) is not documented in the OpenAPI spec —
each intermediate stage is exposed only as an opaque downloadable file, not an inline JSON
schema.

**Inference, explicitly not verified fact.** Third-party/product-level sources describe
Elicit's systematic-review *product* UI as pairing "Supporting quotes for…" and "Reasoning
for…" columns alongside each extracted answer
([anara.com/blog/elicit-literature-reviews](https://anara.com/blog/elicit-literature-reviews);
[cambridge.org — feasibility study using Elicit for data extraction](https://www.cambridge.org/core/journals/research-synthesis-methods/article/using-elicit-ai-research-assistant-for-data-extraction-in-systematic-reviews-a-feasibility-study-across-environmental-and-life-sciences/C97DAEC70C3173A260F0B12E729E7250)).
It is reasoned, not confirmed, that `data.extract.csv` mirrors this. Even if true, this would
not give Eulen a synthesis-free extraction path — the *answer* cell is still model-generated
(extraction is explicitly gated on `questions`/`generate`); the quote is a citation attached
to synthesized content, not a substitute for raw retrieval.

**Verdict: synthesis is fully optional and staged here. Raw retrieval (`searches`-only
configuration) is a second, documented, schema-level-corroborated path to unsynthesized
output, alongside `/search/papers`.**

### 1.5 Research Agent (`/sessions/agents` and related) — synthesis by design, not separable

**Observed.** Operation description: *"Start a stateful Research Agent session. Elicit
investigates the query asynchronously, reports its activity as structured events, and may
produce downloadable artifacts."* ([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).
This is a multi-turn agentic investigation surface (`/sessions/agents`, `.../events`,
`.../messages`, `.../artifacts`, `.../stop`), not a retrieval primitive. Its deliverables are
explicitly generative: `prose` artifacts return `{ text (cleaned), markdown (original),
citations[] }`; `table`, `figure`, and `presentation` artifacts are all model-produced.

**Gap.** The OpenAPI spec defines no `Citation` schema component, so the exact structure of a
citation object (literal quote vs. paper reference only) is undocumented.

**Verdict: no raw-retrieval-only mode exists for the Research Agent. Its entire purpose is
agentic synthesis; there is no parameter to suppress generation.**

### 1.6 Administrative endpoints (usage, sessions, resume, shares)

Not relevant to the raw-vs-synthesis question — these return only session/billing metadata,
never paper content ([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)).

### 1.7 MCP server

**Observed.** The MCP server (`https://elicit.com/api/mcp`) is documented as mirroring the
REST API's functionality as MCP tool calls, OAuth 2.0 authenticated
([docs.elicit.com](https://docs.elicit.com/)). No separate raw/synthesis behavior is
documented for MCP versus REST — treat MCP as inheriting the findings above rather than as an
independently-verified surface; no dedicated MCP tool-by-tool schema page beyond the REST
mirror was found.

### 1.8 Corpus and full-text coverage (background)

**Observed.** `corpus` parameter enum, confirmed in the OpenAPI spec: `elicit` (default,
~138M papers across most domains), `pubmed` (PubMed-only), `clinical_trials` (registered
trials only) ([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)). **Minor
unresolved ambiguity:** whether `clinical_trials` is selectable as a `corpus` value *within*
`/search/papers` itself, versus only reachable via the separate `/search/trials` endpoint, was
reported inconsistently across two fetches of the same material — not load-bearing for the
core question, since `/search/trials` unambiguously exists as its own raw-retrieval endpoint
either way.

**Observed.** Full-text coverage is partial and conditional — confirmed via
[support.elicit.com/en/articles/14758040](https://support.elicit.com/en/articles/14758040-elicit-s-source-for-papers)
and the absence of a `fullText` field anywhere in the `Paper` schema
([docs.elicit.com/openapi.json](https://docs.elicit.com/openapi.json)): full text only for
open-access papers, or subscription papers accessed via Elicit's own browser extension with a
user's personal journal subscription. Otherwise, abstract-only.

### 1.9 Verdict — direct answer to the core question

**Verified fact, per Elicit's own OpenAPI spec and documentation:**

1. Elicit's API is **not** a monolithic pipeline where synthesis is unavoidable on every call.
   A genuine raw-retrieval path exists: `POST /search/papers` and `POST /search/trials` return
   only structured metadata and abstracts, with **no LLM-generated summary, answer, or
   narrative field anywhere in either response schema** — verified against the actual OpenAPI
   JSON, not just prose docs.
2. The `systematic-reviews` endpoint is explicitly staged and separable; a `searches`-only
   configuration is a second, documented path to unsynthesized output.
3. Conversely, `POST /sessions/reports` and the Research Agent (`/sessions/agents`) have **no**
   raw-only mode — synthesis is unavoidable on those call paths, by design.
4. Full paper text is **not** available through the API in the general case — the `Paper`
   schema has no `fullText` field, and Elicit's own help center confirms full-text access is
   conditional (open-access, or subscription+extension); otherwise the system — and therefore
   the API — works from abstracts only.

**Reasoned inference where documentation was ambiguous or silent (explicitly not verified
fact):** the internal column structure of `systematic-reviews`' CSV exports (§1.4), the
`Citation` object structure returned by the Research Agent (§1.5), and the `clinical_trials`
corpus-selectability ambiguity (§1.8).

**Direct architectural answer:** For Eulen's stated goal — running Eulen's own model over
Elicit-retrieved source material without double-processing through Elicit's synthesis layer —
the API provides a genuine, documented raw-retrieval path: `POST /search/papers` (and
`/search/trials`) return unsynthesized metadata and abstracts with zero LLM processing,
corroborated at the schema level. What this raw path does **not** give Eulen is full paper
text in the general case (abstract-only unless open-access), and it does not give Eulen
Elicit's "sentence-level citation" verification mechanism — that mechanism appears
architecturally inseparable from Elicit's own extraction/screening synthesis stages, per the
documentation available. Validating the exact response payload with a live, credentialed test
call was out of scope for this stateless research pass and would be a reasonable next step
before finalizing the integration design.

---

## Part 2 — The seven named academic/scientific databases

Research method: direct fetches of each database's official developer portal / API
documentation / pricing page. Where a page could not be reached (JS-rendered SPA, 403, etc.),
this is flagged explicitly rather than silently filled in from secondary sources.

### 2.1 PubMed (and PubMed Central / NCBI E-utilities)

**(a) API.** **NCBI E-utilities** — nine URL-based server programs (ESearch, EFetch,
ESummary, etc.) over 38 Entrez databases including PubMed and PMC
([NCBI E-utilities Help](https://www.ncbi.nlm.nih.gov/books/NBK25497/)).

**(b) Cost.** Free. No key required for basic use; a free NCBI account API key raises
throughput (same source).

**(c) Content.** PubMed via E-utilities = **metadata + abstracts only** (PubMed itself is a
citation/abstract database, not full-text). **PubMed Central (PMC)** has a distinct **Open
Access Subset** offering true **full text** (XML/plain text, PDFs where available), retrievable
via FTP bulk download, OAI-PMH, the Cloud Service, OA Web Service, E-Utilities, and BioC API.
PMC content outside the OA subset is not bulk/text-mining accessible
([PMC Open Access Subset](https://pmc.ncbi.nlm.nih.gov/tools/openftlist/)).

**(d) Restrictions.** **3 requests/sec without an API key, 10 req/sec with one**; large jobs
should run off-peak (9pm–5am ET) or on weekends. NCBI's Disclaimer/Copyright notice must
remain visible in any product using the data. Abstracts may carry third-party copyright;
commercial reuse must respect the original copyright holder's terms (NLM offers no legal
opinion). Within the PMC OA subset, license sub-tier matters: CC0/CC-BY/CC-BY-SA/CC-BY-ND
permit commercial use, CC-BY-NC variants do not
([NCBI E-utilities Help](https://www.ncbi.nlm.nih.gov/books/NBK25497/);
[PMC OA Subset](https://pmc.ncbi.nlm.nih.gov/tools/openftlist/)).

**(e) Python package.** **Biopython** (`Bio.Entrez` module) — actively maintained, latest
**v1.88 (Aug 6, 2026)** ([PyPI: biopython](https://pypi.org/project/biopython/)).

### 2.2 arXiv

**(a) API.** The **arXiv API** (Atom/XML over HTTP) plus a bulk **"Full Text via S3"**
pipeline and OAI-PMH for metadata harvesting
([arXiv API Help](https://info.arxiv.org/help/api)).

**(b) Cost.** Free, public, no registration required for the metadata API (same source).

**(c) Content.** Metadata + abstracts (CC0-licensed descriptive data). Full PDFs/source files
are downloadable but **may not be re-hosted/served from your own servers** without the
individual submission's explicit license — most submissions carry only arXiv's non-exclusive
distribution license, not a redistribution right
([arXiv API Terms of Use](https://info.arxiv.org/help/api/tou.html)).

**(d) Restrictions.** **Max 1 request per 3 seconds, single connection at a time**, aggregated
across all machines under one operator's control (cannot be circumvented via multiple hosts).
Commercial discovery/search tooling is explicitly permitted, but full-text re-hosting is not;
products may not claim arXiv endorsement, and must display: *"Thank you to arXiv for use of
its open access interoperability."* Commercial projects benefiting financially are asked
(not required) to consider becoming an affiliate/sponsor (same source).

**(e) Python package.** `arxiv` (lukasschwab/arxiv.py) — actively maintained, latest **v4.0.1
(Jul 31, 2026)**, ~1.5K GitHub stars ([libraries.io/pypi/arxiv](https://libraries.io/pypi/arxiv)).

### 2.3 JSTOR

**(a) API.** **No public/programmatic real-time API exists.** The former **Data for Research
(DfR)** program was superseded by **Constellate**, itself **sunset July 1, 2025**
([ITHAKA Labs — Text Mining](https://labs.ithaka.org/projects/text-mining/)). The current
route is **"JSTOR Text Analysis Support"** — a login-gated, request-based dataset delivery
system (not a live API): submit a "Requested Project," ITHAKA approves/denies at its sole
discretion, delivers OCR-derived full text as page-level JSON plus metadata/references, capped
at a document count set at ITHAKA's discretion, download links expiring after 60 days
([JSTOR Text Analysis Support](https://support.jstor.org/hc/en-us/articles/32487330092695-JSTOR-Text-Analysis-Support-Working-with-JSTOR-Full-Text-Datasets)).

**(b) Cost.** Free to request (subject to approval), but strictly **non-commercial scholarly
research only** per the binding terms
([JSTOR Text Analysis Support Terms](https://about.jstor.org/terms/text-analysis-support)).

**(c) Content.** Metadata, OCR-derived full text (page-segmented JSON), and reference/endnote
data where available. No bulk PDFs (same source).

**(d) Restrictions — hard blocker, directly relevant to Eulen.** The terms explicitly prohibit
any commercial purpose, building "a product or service that would substitute for the licensing
and/or use of the original publications," resale/redistribution, and **explicitly prohibit
using the data "to build, train, fine-tune, or otherwise enhance the output of any LLM or
other artificial intelligence model."**
([JSTOR Text Analysis Support Terms](https://about.jstor.org/terms/text-analysis-support)).
**This directly forbids the exact use case Eulen would need** — this is a documented,
verified prohibition, not an inferred risk.

**(e) Python package.** No official/actively-maintained current package. A `jstor` R package
(ropensci) exists for the legacy DfR format only, and its own documentation states it "has not
been adapted to" the post-2021 platform. A `constellate-client` PyPI package exists but targets
the **now-defunct** Constellate service
([PyPI: constellate-client](https://pypi.org/project/constellate-client/);
[github.com/ropensci/jstor](https://github.com/ropensci/jstor/)).

### 2.4 Scopus (Elsevier)

**(a) API.** **Scopus Search API**, Abstract Retrieval API, Author/Affiliation
Retrieval/Search APIs, via the **Elsevier Developer Portal**
([dev.elsevier.com](https://dev.elsevier.com/)).

**(b) Cost.** Free API key, self-service, but the free tier is **non-commercial use only**,
and full functionality additionally requires an institutional Scopus subscription
(IP-authenticated "Institutional Token" access). **Commercial use requires a separate API
license + paid subscription**
([dev.elsevier.com](https://dev.elsevier.com/);
[Elsevier — Overview of APIs](https://www.elsevier.support/dataasaservice/answer/overview-of-elsevier-apis)).

**(c) Content.** **Abstracts, citation metadata, and bibliometric data only — no full text**
(full text is a ScienceDirect concern, not Scopus).

**(d) Restrictions.** Verified official weekly quotas, from the API Key Settings page: **Scopus
Search — 20,000/week, 9 req/sec; Abstract Retrieval — 10,000/week, 9 req/sec; Author Retrieval
— 5,000/week, 3 req/sec; Author Search — 5,000/week, 2 req/sec; Affiliation Retrieval —
5,000/week, 9 req/sec**; HTTP 429 on excess
([dev.elsevier.com/api_key_settings.html](https://dev.elsevier.com/api_key_settings.html)).
Elsevier's TDM policy restricts text-mining/API use to "non-commercial research purposes";
commercial use requires direct negotiation with Elsevier's corporate team
([Elsevier TDM Policy](https://www.elsevier.com/about/policies-and-standards/text-and-data-mining)).

**(e) Python package.** **`pybliometrics`** — actively maintained, **v4.4.1 (Jan 1, 2026)**,
covers Scopus, ScienceDirect, and SciVal ([PyPI: pybliometrics](https://pypi.org/project/pybliometrics/)).

### 2.5 IEEE (IEEE Xplore)

**(a) API.** Four APIs via **developer.ieee.org**: Metadata Search API, DOI API, Open Access
API, Full-Text Access API ([developer.ieee.org/docs](https://developer.ieee.org/docs)).

**(b) Cost.** Registration/API key at developer.ieee.org; the ToS references "license fees
paid by you for use of the APIs, if any," implying tiered/negotiated pricing not published on
the public terms page. Metadata API covers 6M+ documents (same source).

**(c) Content.** Metadata API = metadata + abstracts only. Open Access API = full text for
OA-designated articles only. Full-Text Access API = chargeable (paid) full text. DOI API =
metadata/abstracts for up to 25 DOIs per request (same source).

**(d) Restrictions — hard constraint on commercial use.** The IEEE Developer Portal Terms of
Service state the license is granted **"only... for non-commercial educational, research, or
scientific activities,"** and any other purpose requires **IEEE's prior written approval**
([developer.ieee.org/apps/tos](https://developer.ieee.org/apps/tos)). This is a direct
restriction on building a commercial product on the public API without a separate written
agreement.

**(e) Python package.** IEEE publishes an official "Python 3 SDK" (`xploreapi` module)
directly from its developer portal, not via PyPI; its predecessor ("Python 2 SDK") is marked
as no longer receiving updates. **Unverified/gap:** current maintenance activity of the
Python 3 SDK could not be confirmed via direct fetch. No independently-maintained,
verifiably-active third-party PyPI package was found — flagged as a gap.

### 2.6 Springer (Springer Nature)

**(a) API.** Three APIs via the **Springer Nature Developer Portal / Data Solutions**:
**Metadata API**, **Open Access API**, and **TDM/Full Text API**
([dev.springernature.com](https://dev.springernature.com/);
[Data Solutions](https://datasolutions.springernature.com/)).

**(b) Cost.** **Open Access API has a genuine free tier**: Basic plan = **500 hits/day,
throttled at 100 hits/min**, one API key/account, no cost. Premium (institutions/enterprise) =
10,000 hits/day, 300 hits/min, custom pricing. **TDM/Full Text API** is subscription/pay-as-
you-go, with expanded limits for academic/government institutions
([Open Access API pricing](https://datasolutions.springernature.com/products/open-access/);
[TDM API](https://datasolutions.springernature.com/products/tdm/)).

**(c) Content.** **Open Access API = metadata AND full text**, but only for the ~460,000+
open-access documents. **Metadata API** covers ~12M documents, metadata + abstracts only, no
full text. **TDM/Full Text API** = full structured text (articles, tables, figures,
references) for licensed/subscribed content. **Partially verified:** the live dev-portal
pages are JavaScript-rendered and could not be fully direct-fetched; content above is
corroborated via search-result excerpts of the same official domain, not a complete direct
fetch — flagged as partially verified.

**(d) Restrictions.** Users accept "SN API Terms" plus a separate TDM Reservation policy;
commercial use is explicitly supported via paid/negotiated tiers — **unlike IEEE, Elsevier,
and JSTOR's non-commercial-only free tiers, Springer Nature has an actual commercial path.**

**(e) Python package.** **Official, Springer Nature–maintained**: `springernature_api_client`
(GitHub org `springernature`) — latest **v0.0.10, released Aug 10, 2026**, actively updated,
though still pre-1.0
([github.com/springernature/springernature_api_client](https://github.com/springernature/springernature_api_client);
[PyPI](https://pypi.org/project/springernature-api-client/)).

### 2.7 ScienceDirect (Elsevier)

**(a) API.** **Article (Full Text) Retrieval API** and **ScienceDirect Search API v2**, via
the same Elsevier Developer Portal as Scopus
([dev.elsevier.com/sd_apis.html](https://dev.elsevier.com/sd_apis.html)).

**(b) Cost.** Same model as Scopus — free API key for non-commercial academic/public-
sector/charity use; commercial use requires an API license + subscription
([dev.elsevier.com](https://dev.elsevier.com/)).

**(c) Content.** The Article Retrieval API **"returns an article (or abstract or full-text,
depending on the developer's entitlements)"** — in practice, subscribers/institutionally-
entitled users get full text, non-subscribers get abstract-only even with a valid free API
key. Full programmatic full-text access for non-subscribers/commercial users must be
separately negotiated with Elsevier's Permission Helpdesk
([dev.elsevier.com/sd_apis.html](https://dev.elsevier.com/sd_apis.html); corroborated via
[Elsevier ScienceDirect API support](https://service.elsevier.com/app/answers/detail/a_id/37164/supporthub/sciencedirect/)).

**(d) Restrictions.** Verified official weekly quotas: **Article Retrieval — 50,000/week
(unlimited for dedicated Text Mining keys), 10 req/sec; Serial Title — 20,000/week, 6 req/sec;
ScienceDirect Search v2 — 20,000/week, 2 req/sec**
([dev.elsevier.com/api_key_settings.html](https://dev.elsevier.com/api_key_settings.html)).
Elsevier's TDM policy restricts text mining to non-commercial research at subscribing
institutions by default; commercial exploitation requires a negotiated corporate agreement
([Elsevier TDM Policy](https://www.elsevier.com/about/policies-and-standards/text-and-data-mining)).

**(e) Python package.** Same as Scopus — **`pybliometrics`** explicitly covers ScienceDirect
(v4.4.1, Jan 2026).

### 2.8 Comparative summary — the seven named databases

| Source | Free API today? | Commercial-use path? | Full text via API? | Verdict |
|---|---|---|---|---|
| **PubMed / PMC** | Yes, no key needed (E-utilities) | Yes, cleanly — PMC OA subset (CC0/CC-BY tiers) permits commercial reuse | Full text for PMC OA subset only | **Genuinely usable free route today**, restricted to the OA subset for commercial safety |
| **arXiv** | Yes | Yes for metadata/discovery; **not** for re-hosting full PDFs commercially | Abstracts/metadata via API; PDFs downloadable, not re-servable | **Usable for metadata/discovery**, not as a redistributable full-text corpus |
| **JSTOR** | No live API at all | **No — and its terms explicitly ban the LLM-training use case** | Full OCR text via manual, non-commercial-only dataset request | **Not usable for Eulen's purpose** — a documented, hard ToS blocker |
| **Scopus** | Yes (free key) | No — free tier non-commercial only, paid license needed for commercial | Abstracts/metadata only, never full text | **Metadata-only; paid-only for commercial use** |
| **IEEE Xplore** | Yes (free key) | No — restricted to non-commercial research without IEEE's written approval | Only OA-designated or paid-chargeable content | **Effectively paid/negotiated-only for a commercial product** |
| **Springer Nature** | Yes, real free tier (500 hits/day, OA API) | **Yes** — commercial supported via paid/negotiated TDM tiers | OA API = real full text (OA subset only); Metadata API = abstracts only | **Best-positioned of the closed publishers** — has both a real free tier and a genuine commercial path |
| **ScienceDirect** | Yes (free key) | No at no cost — full text for non-subscribers needs negotiated permission | Abstract-only free; full text needs subscription | **Abstract-only free; paid-only for full text/commercial** |

**Bottom line:** Only **PubMed/PMC** (Open Access subset) and **arXiv** offer a genuinely
free, self-service, commercially-usable programmatic route today with no negotiation required.
**Springer Nature** is the only closed publisher of the seven with both a real free tier and a
documented paid commercial path. **Scopus, IEEE, and ScienceDirect** gate commercial use
behind a negotiated license/subscription despite offering free non-commercial API keys.
**JSTOR has no live API and its terms explicitly prohibit the AI/LLM training use case Eulen
would need** — a hard blocker, not merely a cost question.

---

## Part 3 — Broader source landscape

### 3.1 Semantic Scholar (Academic Graph API)

**(a) Access.** REST API at `api.semanticscholar.org/graph/v1` — `/paper/search`,
`/paper/batch`, `/paper/{id}`, `/author`, `/recommendations`, plus a bulk `/datasets` API
([semanticscholar.org/product/api](https://www.semanticscholar.org/product/api)).

**(b) Free/paid + rate limits — a real risk for a commercial product.** No key required for
most endpoints, but **unauthenticated traffic shares a single global pool: 5,000 requests per
5 minutes total across the entire internet**, trivially exhausted by other consumers (same
source). With a key: **1 req/sec on `/paper/batch`, `/paper/search`, `/recommendations`; 10
req/sec elsewhere**
([github.com/allenai/s2-folks](https://github.com/allenai/s2-folks/blob/main/API_RELEASE_NOTES.md)).
**Critical gate: Semantic Scholar has stated they are "no longer approving key requests for
third-party apps"** and no longer accept requests from free email domains, with a ~1-month
backlog even for eligible requests as of the most recent statement found
([x.com/@SemanticScholar](https://x.com/SemanticScholar/status/1834334430237958546);
corroborated at
[github.com/allenai/s2orc/issues/54](https://github.com/allenai/s2orc/issues/54)). **Eulen
cannot assume production key approval — this should be treated as a real access risk, not
assumed away.**

**(c) Content.** Paper metadata, citation graph, author data, abstracts, aggregated
open-access PDF *links* (not hosted full text), SPECTER2 embeddings. Not a full-text host.

**(d) Restrictions.** License prohibits repackaging/reselling/sublicensing the API; requires
attribution; underlying paper data carries mixed licenses (CC BY-NC, ODC-BY, etc.) needing
individual respect; liability capped at $100; access is "at will," revocable without notice
([semanticscholar.org/product/api/license](https://www.semanticscholar.org/product/api/license)).

**(e) Python package.** `semanticscholar` (unofficial, danielnsilva) — **v0.12.0, Mar 29,
2026**, 467 GitHub stars, MIT license
([PyPI](https://pypi.org/project/semanticscholar/)).

### 3.2 OpenAlex

**(a) Access.** REST API at `api.openalex.org` — `/works`, `/authors`, `/institutions`,
`/concepts` ([help.openalex.org](https://help.openalex.org/)).

**(b) Free/paid — changed substantially in 2026.** **As of February 2026, an API key is now
mandatory for production use**, moved to **usage-based billing**
([blog.openalex.org](https://blog.openalex.org/openalex-api-new-features-and-usage-based-pricing/);
[help.openalex.org — Pricing](https://help.openalex.org/hc/en-us/articles/24397762024087-Pricing)).
Free key = $1/day usage budget: unlimited single-entity lookups (free), 10,000 list/filter
calls ($0.0001 each), 1,000 search calls ($0.001 each), or 100 PDF/XML downloads ($0.01 each).
Paid: pay-as-you-go in $1 increments (credits expire 3 months), or annual — **Member
$5,000/yr, Member+ $10,000/yr, Partner $20,000+/yr** (same source). **Important nuance:** the
underlying 480M-work dataset remains free to bulk-download/snapshot outside the metered API —
"charging for the service, not the data" — a local snapshot ingestion could sidestep per-call
billing entirely
([blog.openalex.org](https://blog.openalex.org/openalex-api-new-features-and-usage-based-pricing/)).

**(c) Content.** Metadata + abstracts (delivered as an inverted index, not raw text) +
citation/concept graph; PDF/XML full-text retrieval is a separate, metered operation, not a
default field.

**(d) Restrictions.** No commercial-use prohibition found; CC0/open data. Cost is the real
constraint for a chat product doing many searches per user turn.

**(e) Python package.** `pyalex` (J535D165) — PyPI shows latest release "over 2 years ago,"
i.e., **predates the 2026 mandatory-key/billing overhaul** — should be assumed stale and
likely needs patching before production use
([github.com/J535D165/pyalex](https://github.com/J535D165/pyalex);
[PyPI](https://pypi.org/project/pyalex)).

### 3.3 CrossRef

**(a) Access.** REST API at `api.crossref.org` — `/works`, `/journals`, `/funders`; no
sign-up required ([crossref.org REST API docs](https://www.crossref.org/documentation/retrieve-metadata/rest-api/)).

**(b) Free/paid.** Free, no explicit published numeric rate limit; a "polite pool" (faster,
more consistent service) is granted by adding `mailto=` to requests. A separate paid product,
**Metadata Plus**, exists for higher-volume/SLA commercial use, but the base REST API is free
(same source).

**(c) Content.** Bibliographic metadata (DOIs, titles, authors, funding, license info,
ORCID/ROR links) and, where publishers supply them, abstracts. **Not full text** — full-text
access is a separate TDM link-resolution service pointing to publisher servers, gated by
publisher-set permissions
([crossref.org — Text and Data Mining](https://www.crossref.org/documentation/retrieve-metadata/text-and-data-mining/)).

**(d) Restrictions.** Metadata is **CC BY 4.0** (broad reuse with attribution); abstracts
specifically may carry separate publisher copyright.

**(e) Python package.** `habanero` (sckott) — actively maintained, recently migrated to
`httpx`/`uv` ([github.com/sckott/habanero](https://github.com/sckott/habanero);
[PyPI](https://pypi.org/project/habanero/)).

**Notable, directly relevant to Part 4's credibility discussion:** CrossRef also hosts the
**Retraction Watch database**, acquired from the Center for Scientific Integrity in September
2023 and made freely available — queryable via
`https://api.crossref.org/v1/works?filter=update-type:retraction`, or as a full CSV download
via the Crossref Labs API. Retractions from both Crossref members and Retraction Watch are
identified in the `update-to` field, with a `source` value of `publisher` or
`retraction-watch`, and the dataset is updated every working day
([crossref.org — Retraction Watch](https://www.crossref.org/documentation/retrieve-metadata/retraction-watch/);
[crossref.org/labs/retraction-watch](https://www.crossref.org/labs/retraction-watch/)). See
Part 4.2 for how this applies to source-credibility architecture.

### 3.4 CORE

**(a) Access.** REST API v3 at `api.core.ac.uk` — search, works, data-providers endpoints
([core.ac.uk/services/api](https://core.ac.uk/services/api) — page title/existence confirmed;
direct fetch returned HTTP 403 to automated tooling during this research, so full docs body
was not directly retrievable — flagged as a verification gap below).

**(b) Free/paid.** Free and usable without registration, subject to rate limiting;
registering for a free key raises limits; faster/paid tiers exist for institutional members.
**Unverified/gap:** exact rate-limit numbers found only via third-party secondary sources, not
confirmed against CORE's own docs directly (which returned 403 on every fetch attempt).

**(c) Content.** As of a Nov 2025 count, CORE indexes ~431M metadata records, with ~323M
free-to-read full-text links and ~46M full texts hosted directly by CORE — a genuine
full-text aggregator, distinctive among these sources
([en.wikipedia.org/wiki/CORE_(research_service)](https://en.wikipedia.org/wiki/CORE_(research_service))
— used only as secondary corroboration after primary fetches were blocked; treat exact figures
as best-available, not primary-verified).

**(d) Restrictions.** TDM access conditions were described as "under review" in the secondary
source consulted — **unverified/gap**, needs direct confirmation from CORE before relying on
it commercially.

**(e) Python package.** `pyoacore`, the only package under the official `oacore` GitHub
organization, is minimally active — 10 commits total, 5 stars, generated via Swagger Codegen
for a 2017 hackathon, no evidence of recent maintenance
([github.com/oacore/pyoacore](https://github.com/oacore/pyoacore)) — a maintenance red flag,
not a safe dependency as-is.

### 3.5 DOAJ (Directory of Open Access Journals)

**(a) Access.** REST API v4 at `doaj.org/api/docs`
([doaj.org/api/docs](https://doaj.org/api/docs)).

**(b) Free/paid.** Free, no key needed for read access — API keys are issued only to
publishers *submitting* data to DOAJ, not to consumers. Rate limit: **2 requests/second**
system-wide, burst queueing up to 5 requests averaged to that rate (same source).

**(c) Content.** Journal and article **metadata only** (title, DOI, abstract where supplied,
license, full-text URL pointing off-site) — DOAJ is a directory/index, not a full-text host
([blog.doaj.org](https://blog.doaj.org/2025/06/15/how-i-use-doaj-metadata-in-my-work-and-research/)).

**(d) Restrictions.** Article metadata is released under **CC0 1.0** (public domain
dedication) — the cleanest license of any source reviewed in this document, no attribution
legally required.

**(e) Python package.** `DOAJ-in-Python` (ian-nai) — a single-file unofficial wrapper with
minimal activity (7 commits, 1 star, no PyPI listing) — effectively unmaintained; a thin
custom client is likely the safer route
([github.com/ian-nai/DOAJ-in-Python](https://github.com/ian-nai/DOAJ-in-Python)).

**Notable, directly relevant to Part 4's credibility discussion:** DOAJ itself functions as a
**positive-list / vetting mechanism** for journal legitimacy — inclusion requires meeting
DOAJ's editorial and transparency criteria, making DOAJ membership itself a usable
credibility signal (a journal *not* in DOAJ is not necessarily predatory, but DOAJ inclusion is
a meaningful positive signal). See Part 4.2.

### 3.6 bioRxiv / medRxiv

**(a) Access.** REST API at `api.biorxiv.org` (bioRxiv) and `api.medrxiv.org` (medRxiv) —
`/details/[server]/[interval|DOI]` and `/pubs/[server]/[interval]`, JSON/XML/HTML, paginated
100/call ([api.biorxiv.org](https://api.biorxiv.org/);
[api.biorxiv.org/pubs/help](https://api.biorxiv.org/pubs/help)).

**(b) Free/paid.** The metadata API is free, no key documented. Bulk **full-text** access for
TDM is a separate, **requester-pays Amazon S3 bucket** — free of markup, but the requester
covers AWS egress costs ([biorxiv.org/tdm](https://www.biorxiv.org/tdm) — title/existence
confirmed via search index; direct fetch returned 403, so the cost mechanism is
**partially unverified**, confirmed only via a secondary search snippet).

**(c) Content.** Metadata + abstract via the REST API. Full text (JATS XML) is available only
through the S3 TDM bucket, not the free JSON API.

**(d) Restrictions — significant, directly relevant to Eulen.** Authors retain copyright and
individually choose the license per preprint. Per an independent license-tracking analysis,
**roughly 75% of bioRxiv preprints use no-commercial-use licenses** (CC BY-NC, CC BY-NC-ND,
etc.) rather than CC BY
([blog.dhimmel.com — "The licensing of bioRxiv preprints"](https://blog.dhimmel.com/biorxiv-licenses/)).
**The majority of bioRxiv/medRxiv content is not clear for reuse in a commercial AI product's
outputs without per-article license checking** — this is a concrete, documented compliance
risk, not a rounding error, if this content is surfaced to end users.

**(e) Python package.** No dominant Python wrapper found; most existing tooling is R-based
(`medrxivr`). The raw API is simple JSON-over-HTTP, so direct `requests` calls are the
realistic path — flagged as a gap (no package to name).

### 3.7 Google Scholar

**(a) Access.** **No official API exists** — long-standing and confirmed current
([casrai.org/dictionary/term/google-scholar-api](https://casrai.org/dictionary/term/google-scholar-api)).

**(b) Free/paid.** N/A directly; third-party scraping-as-a-service wrappers charge per search.
**SerpApi** Google Scholar API: free tier 250 searches/mo, then **$25/mo for 1,000** scaling up
to **$2,750/mo for 500,000**, plus further "Cloud" tiers up to $106,050/mo for 54M searches;
cached searches don't count against quota ([serpapi.com/pricing](https://serpapi.com/pricing)).

**(c) Content.** Search-result-page scrapes: titles, snippets, citation counts, author-profile
links — never full text.

**(d) Restrictions — high legal risk for a commercial product.** Google Scholar's
`robots.txt` explicitly **disallows `/scholar` and `/search`** for general user-agents
([scholar.google.com/robots.txt](https://scholar.google.com/robots.txt)). Google's Terms of
Service prohibit "using automated means to access content from any of our services in
violation of the machine-readable instructions on our web pages" (i.e., robots.txt), and
separately prohibit unauthorized automated querying generally
([policies.google.com/terms](https://policies.google.com/terms)). Practical enforcement is
real and documented: the most popular open-source wrapper, `scholarly`, explicitly warns that
querying "will lead to Google Scholar blocking your requests and may eventually block your IP
address," and documents proxy requirements to work around blocking
([PyPI: scholarly](https://pypi.org/project/scholarly/)). Third-party paid wrappers (SerpApi
etc.) absorb this risk on their own infrastructure but do not eliminate the underlying legal
exposure of building a paid product on scraped Google content.

**(e) Python package.** `scholarly` (scholarly-python-package org) — GitHub shows 1.9k stars,
751 commits, active-looking CI, but **the PyPI release itself is stuck at v1.7.11 from January
2023** — a real gap between "repo looks alive" and "the installable package is current"
([PyPI](https://pypi.org/project/scholarly/);
[github.com/scholarly-python-package/scholarly](https://github.com/scholarly-python-package/scholarly)).

**Verdict:** Given no official API, an explicit robots.txt disallow, an explicit ToS
prohibition, and documented active IP-blocking enforcement against direct scraping, the only
commercially-defensible path to Google Scholar data is a paid third-party wrapper that
absorbs that risk on its own infrastructure — not a self-hosted scraper.

### 3.8 Google Books API

**(a) Access.** REST API at `www.googleapis.com/books/v1` (Volumes, Bookshelves)
([developers.google.com/books/docs/v1/using](https://developers.google.com/books/docs/v1/using)).

**(b) Free/paid.** API key (or OAuth) required for all public-data requests. **Unverified/gap:**
free-tier daily quota is cited inconsistently across sources (1,000/day in older references,
10,000/day in more recent ones); Google's own fetched docs page did not state a number
explicitly — confirm directly in Google Cloud Console before capacity planning.

**(c) Content.** Rich metadata (title, authors, publisher, categories, page count) plus
snippet/preview-level text gated by `accessInfo.viewability` (`FULL`/`PARTIAL`/`SAMPLE`/`NONE`)
— not full text for copyrighted in-print books; full text only for public-domain works.

**(d) Restrictions.** Access level "varies by book/territory" per the end user's location —
outside Eulen's control.

**(e) Python package.** Multiple small competing unofficial wrappers exist, none dominant;
given the thin API surface, direct `requests` calls are a reasonable default.

### 3.9 Internet Archive / Open Library

**(a) Access.** Open Library REST API (`openlibrary.org`) for book metadata/search/covers,
plus the archive.org item API for full-text "Search Inside" and full-item access
([openlibrary.org/developers/api](https://openlibrary.org/developers/api)).

**(b) Free/paid.** Fully free, no API key required. Rate is roughly 1 req/sec unidentified, **3
req/sec with a descriptive `User-Agent` including a contact email** — an honor-system "polite
pool," similar in spirit to OpenAlex/CrossRef (same source).

**(c) Content.** Book/author/work metadata, cover images, and — distinctively — a "Search
inside" full-text search API across millions of scanned books: genuine full-text capability,
not just metadata.

**(d) Restrictions — directly relevant to production scale.** Open Library's own docs state
the service prioritizes "open-source and mission-aligned projects" and "library and education
tools," and explicitly says it is **"not intended as a bulk data backend or high-traffic
commercial infrastructure"** — commercial/high-volume use is asked to contact
`openlibrary@archive.org` directly rather than being a self-service given right (same source).
This is a real constraint at any meaningful production scale, not a blanket-free commercial
resource.

**(e) Python package.** `internetarchive` (official, Internet Archive–maintained) — v5.9.0,
actively maintained, ships both a CLI (`ia`) and Python module
([PyPI](https://pypi.org/project/internetarchive/)).

### 3.10 ERIC (Education Resources Information Center)

**(a) Access.** REST API, base URL `https://api.ies.ed.gov/eric/`, parameters `search=`,
`rows=`, `start=`, `fields=`, `format=json|xml|csv` — verified via third-party technical
writeups referencing actual query construction; ERIC's own `eric.ed.gov/?api=` documentation
page is a client-rendered SPA that returned only navigation chrome to automated fetching, so
explicit key-requirement/rate-limit statements from ERIC's own docs are an **unverified/gap**
— keylessness is inferred from the absence of key parameters in every third-party usage
example found, not from a confirmed ERIC statement.

**(b) Free/paid.** Free, U.S. federal government service (Institute of Education Sciences), no
paid tier found.

**(c) Content.** Metadata + abstracts; many (not all) records advertise "Full text available
on ERIC" — particularly older/public-domain government-funded education documents — while
others link out. Not uniformly full-text.

**(d) Restrictions.** ERIC explicitly states it "does not retain copyright to the works
indexed... and cannot grant permission to use indexed works under copyright protection" —
commercial use/redistribution is the individual copyright holder's call; U.S.-government-
authored documents are public domain, but contractor-authored ones are not automatically so
([eric.ed.gov/?copyright](https://eric.ed.gov/?copyright)).

**(e) Python package.** No actively-maintained dedicated Python wrapper identified; direct
`requests` calls against the JSON endpoint are the documented pattern in every third-party
example found — flagged as a gap.

### 3.11 Additional sources investigated

**arXiv** was independently re-confirmed here as the strongest general-purpose free source (see
§2.2 for the full writeup) — chosen as the "additional strong-fit source" candidate because it
is unambiguous on licensing (unlike Google Scholar) and directly relevant to a
university-student STEM audience.

**OpenStax** — investigated and **explicitly ruled out** as a silently-assumed-free OER
source. No public developer API exists (third-party scrapers hit an undocumented internal CMS
endpoint, not a supported API). More materially, **OpenStax's own licensing page states all
its textbooks use CC BY-NC-SA uniformly and explicitly states "commercial use is prohibited
under the standard license,"** with a manual request-form process for exceptions
([help.openstax.org — Commercial use under the Creative Commons License](https://help.openstax.org/s/article/Commercial-use-under-the-Creative-Commons-License);
[help.openstax.org — Licensing information](https://help.openstax.org/s/article/Licensing-information-of-OpenStax-textbooks)).
This directly contradicts a common assumption that OpenStax is free-for-any-use — flagged
explicitly since it is the kind of assumption that gets silently carried over wrong.

**e-Marefa** (Arabic-language academic database) — actively searched for, given Eulen's
bilingual English/Arabic scope. Confirmed to exist and be substantial (~7M records, ~400K
full-text Arabic articles), but it is an institutional-subscription database product
(comparable to EBSCO), not a public API — no self-service programmatic access route was found
([emarefa.net](https://emarefa.net/);
[zendy.io/blog — Zendy and e-Marefa Partner](https://zendy.io/blog/zendy-and-e-marefa-partner-to-expand-access-to-arabic-academic-content)).
**No Arabic-specific open-access source with genuine public API access was found that meets
the same bar as the English-language sources above** — flagged as a real gap given Eulen's
bilingual design, not silently omitted.

### 3.12 Comparison table — broader source landscape

| Source | API/Package Availability | Free vs Paid | Metadata vs Full-Text | Notable Restrictions |
|---|---|---|---|---|
| **Semantic Scholar** | Official REST API; `semanticscholar` pkg actively maintained (Mar 2026) | Free, but shared unauth pool (5,000/5min) is fragile; **key approval for third-party/commercial apps not currently guaranteed — Semantic Scholar has stated it is not approving new third-party keys** | Metadata + abstracts + OA PDF *links* (not hosted full text) | No resale/repackaging of API; attribution required; underlying data mixed-licensed (CC BY-NC etc.) |
| **OpenAlex** | Official REST API; `pyalex` pkg stale (2+ yrs, predates Feb 2026 overhaul) | **Now usage-based (Feb 2026):** key mandatory, $1/day free credit, paid tiers $5K–$20K+/yr | Metadata + abstract (inverted index); full-text PDF download separately metered | Full raw dataset remains free to bulk-download outside the metered API |
| **CrossRef** | Official REST API, no key; `habanero` pkg actively maintained | Free (polite pool via `mailto`); paid "Metadata Plus" for scale/SLA | Metadata + publisher-supplied abstracts only; full text via separate TDM link resolution | Metadata CC BY 4.0; also hosts the free Retraction Watch database (credibility signal, see Part 4.2) |
| **CORE** | REST API v3 (docs 403'd to automated verification — partially unverified); official `pyoacore` pkg nearly abandoned (2017) | Free, unregistered use allowed; faster/paid tiers for institutions | Genuine full-text aggregator: ~46M full texts hosted directly, ~323M full-text links (secondary-sourced figure) | TDM access conditions described as "under review" in the source used — unverified, needs direct confirmation |
| **DOAJ** | Official REST API v4, no consumer key; unofficial pkg nearly unmaintained | Free; keys reserved for publisher data submission, not consumers | Metadata + abstract only; full-text is an off-site URL | Metadata is **CC0** — cleanest license reviewed; DOAJ inclusion itself is a usable journal-legitimacy signal |
| **bioRxiv / medRxiv** | Official REST API; no actively-maintained Python package found | Metadata API free; full-text bulk via requester-pays S3 only | Metadata + abstract via API; full JATS XML text only via paid-egress S3 | **~75% of preprints use no-commercial-use licenses** — major reuse risk for surfaced content |
| **Google Scholar** | **No official API.** `scholarly` pkg exists but PyPI release stale (Jan 2023); paid wrappers (SerpApi) fill the gap | No first-party tiers exist; SerpApi $0–$106K+/mo | Search-result snippets/citation counts only, never full text | **robots.txt disallows `/scholar`/`/search`; ToS bans automated querying; `scholarly` itself documents active IP-blocking enforcement** — highest legal/ops risk source reviewed |
| **Google Books API** | Official REST API, key required; several small unofficial wrappers, none dominant | Free tier exists; exact current daily quota **unverified** (conflicting figures) | Metadata + gated preview/snippet text; full text only for public-domain works | Access level varies by book and end-user territory, outside Eulen's control |
| **Internet Archive / Open Library** | Official REST APIs, no key required; official `internetarchive` pkg actively maintained | Free; higher rate via polite `User-Agent` | Genuine full-text: "Search inside" across millions of scanned books, plus metadata | **Explicitly not intended as "high-traffic commercial infrastructure"** — production scale needs direct outreach |
| **ERIC** | REST API at `api.ies.ed.gov/eric/` (verified via third-party usage; official docs page unfetchable) | Free, U.S. federal service | Metadata + abstracts; many but not all records have full-text PDFs | ERIC explicitly disclaims ability to grant reuse permission — copyright sits with the original holder |
| **arXiv** | Official REST API + OAI-PMH + S3 bulk; `arxiv` pkg (v4.0.1) actively maintained | Free; 1 req/3sec live-API rate limit | Metadata (CC0) fully open; PDFs/source not freely redistributable from Eulen's own servers | Cannot host/serve arXiv PDFs without per-paper license clearance |
| **OpenStax** *(ruled out)* | No public API | Free to read, but... | Full text (textbook HTML/PDF), when read directly on OpenStax | **CC BY-NC-SA — commercial use explicitly prohibited** under the standard license |
| **e-Marefa** *(gap flagged)* | No public API found | Institutional subscription only | Full text (~400K Arabic articles) via subscription | No self-service programmatic access route identified |

**Unverified/gap items, flagged explicitly rather than silently assumed:**
1. CORE's exact numeric rate limits and commercial-TDM policy — official docs 403'd to
   automated fetch; only third-party-sourced figures obtained.
2. bioRxiv/medRxiv's S3 TDM exact cost structure — existence confirmed, cost mechanism only
   secondary-sourced (source page also 403'd).
3. Google Books API's current exact daily free quota — conflicting figures found, Google's own
   fetched docs page did not state a number.
4. ERIC's own API documentation page could not be verified for an explicit key-requirement or
   rate-limit statement (client-rendered SPA); keylessness is inferred from absence in
   third-party examples, not confirmed by ERIC directly.
5. No Arabic-language open-access source with genuine public API access was found — a real gap
   relative to Eulen's bilingual scope, surfaced here as an open question rather than resolved
   by omission.

---

## Part 4 — Web search / crawling / scraping architecture options

### 4.1 Firecrawl — grounded in its actual API and pricing

Research method: direct fetches of `docs.firecrawl.dev` and `firecrawl.dev/pricing`.

**(a) What Firecrawl's API actually returns.** Firecrawl exposes several distinct endpoints,
not a single "scrape" primitive:
- **`/scrape`** — extracts content from a single URL in multiple formats: **markdown**
  ("clean, LLM-ready text"), **HTML** (full markup), plus metadata (title, description,
  language, keywords, Open Graph tags, status code, content type)
  ([docs.firecrawl.dev/introduction](https://docs.firecrawl.dev/introduction)).
- **`/search`** — web search combined with *optional* scraping. **Observed, directly
  relevant to raw-vs-synthesis:** without `scrapeOptions` configured, the endpoint returns
  only `(url, title, description)` per result — a raw search-result list, no content
  synthesis. With `scrapeOptions` set, it additionally returns full `markdown`, `html`,
  `rawHtml`, `links`, and `screenshot` per result
  ([docs.firecrawl.dev/api-reference/endpoint/search](https://docs.firecrawl.dev/api-reference/endpoint/search)).
  Parameters include `sources` (`web`/`images`/`news`), `categories` (`github`/`research`/
  `pdf`), `includeDomains`/`excludeDomains`, `country`/`location`, `tbs` (time-based
  filtering), and `highlights` (query-relevant text highlights) — same source.
- **`/crawl`** — recursively gathers content from an entire site.
- **`/map`** — discovers all URLs on a website (sitemap-style enumeration, no content
  extraction).
- **`/parse`** — converts local PDFs, DOCX, XLSX, and HTML files to markdown or structured
  JSON.
- **Interact** — clicking/form-filling/dynamic-content extraction on a page, with execution
  output and live-view URLs for monitoring.
- **Agent** — "autonomous web data gathering powered by AI," a distinct, higher-level
  generative capability layered on top of the above primitives.

**(b) Pricing** (from [firecrawl.dev/pricing](https://www.firecrawl.dev/pricing)):

| Tier | Price | Credits/mo | Concurrency |
|---|---|---|---|
| Free | $0 | 1,000 | 2 |
| Hobby | $16/mo (billed yearly) | 5,000 | 5 |
| Standard | $83/mo (billed yearly) | 100,000 | 50 |
| Growth | $333/mo (billed yearly) | 500,000 | 100 |
| Scale | $599/mo (billed yearly) | 1,000,000 | 150 (extra credits $397/350k) |
| Enterprise | Custom | Unlimited pages | Custom, dedicated SLA |

Credit costs per operation: **Scrape/Crawl/Map/Monitor = 1 credit/page; Search = 2 credits per
10 results; Interact = 2 credits per browser-minute; Agent = 5 free daily runs, then dynamic
pricing.** Firecrawl states it "only charge[s] for successful requests" — failures are free
(same source).

**(c) Caching / change-tracking — directly relevant to the freshness question in §4.3.**
**Observed:** Firecrawl has a **built-in change-tracking feature** distinct from generic
caching: with `changeTracking` enabled, every scrape stores a snapshot and compares it against
the previous snapshot for that URL, returning one of four statuses — **New** (first scrape),
**Same** (unchanged), **Changed** (with diff data), or **Removed** (page no longer
accessible). Two diff modes exist: **git-diff mode** (line-by-line, like `git diff`) and
**JSON mode** (field-level comparison against a caller-defined schema, e.g. tracking a price
or availability field specifically). Snapshots persist indefinitely and do not expire; basic
tracking and git-diff mode carry no extra credit cost, JSON mode costs 5 credits/page
([docs.firecrawl.dev/features/change-tracking](https://docs.firecrawl.dev/features/change-tracking)).
This is a real, documented mechanism Eulen's caching layer could build directly on rather than
needing to invent its own diffing logic from scratch.

### 4.2 Web search API landscape for the user-toggleable "web search" capability

This is a distinct question from Firecrawl's role — per `AIMWARE_CONCEPT.md` §4.10.1, web
search is user-toggleable with agentic (model-decided) per-turn invocation, while Firecrawl
is native, non-toggleable infrastructure. The API a "web search" capability calls needs to be
fast enough for a mid-conversation, per-turn agentic decision — closer to a synchronous tool
call than a batch scraping job.

**Brave Search API.**
**(a)** Free tier: **$5/month in credits** applied automatically. Paid: **Search — $5 per
1,000 requests, 50 queries/sec capacity; Answers (AI-synthesized) — $4 per 1,000 requests + $5
per million tokens, 2 queries/sec capacity**; custom Enterprise pricing
([brave.com/search/api](https://brave.com/search/api/)).
**(b)** Returns **both** modes: raw results (Web endpoint — "complete search results: URLs,
text, news, images") and AI-synthesized Answers ("summarized, completed answers... grounding
supported by citations," with streaming support) — same source.
**(c)** Explicitly positioned for agentic use: Brave states it "excels in RAG pipelines" and
calls itself "the leading search tool for applications that use Claude MCP," citing chatbots,
coding assistants, and AI-search engines needing "real-time data to reduce hallucinations"
(same source). The 50 req/sec capacity on the raw Search tier is well-suited to per-turn
agentic calls; the Answers tier's 2 req/sec cap is comparatively tight for high-concurrency
use.

**Bing Search API / Azure — status change, verify against current reality.**
**Observed, important and time-sensitive:** the classic **Bing Search APIs (v7) were fully
retired on August 11, 2025** — new resource creation was disabled in Azure as of February
2025, the formal retirement notice posted May 13, 2025, and public endpoints now return HTTP
410 Gone
([learn.microsoft.com/en-us/lifecycle/announcements/bing-search-api-retirement](https://learn.microsoft.com/en-us/lifecycle/announcements/bing-search-api-retirement)).
Microsoft's recommended replacement is **"Grounding with Bing Search"** as part of **Azure AI
Agents** — but this is **not a drop-in replacement**: the old API returned structured search
results directly to an application; the new offering gives web-derived context to an AI agent
which then generates the response, and requires standing up an entire Azure AI project
(resource groups, model deployment) rather than a simple API key
([ppc.land — Microsoft ends Bing Search APIs](https://ppc.land/microsoft-ends-bing-search-apis-on-august-11-alternative-costs-40-483-more/);
[windowsforum.com — Microsoft Retires Bing Search APIs](https://windowsforum.com/threads/microsoft-retires-bing-search-apis-what-developers-need-to-know-about-the-transition-to-azure-ai-agents.365785/)).
**Practical implication for Eulen: Bing is no longer a simple raw-search-results API option —
it is now an Azure-platform-committed, agent-shaped product**, and independent reporting cites
the replacement costing 40–483% more than the retired API depending on usage pattern (same
source). This should be treated as a meaningfully changed landscape versus older general
knowledge about Bing Search API.

**SerpApi.**
**(a)** Month-to-month, cancel anytime; pricing spans free ($0) to **$98,325/month for 50M
searches**, with optional "speed mode" multipliers (1x/2x/4x base price) for faster response
times ([serpapi.com/pricing](https://serpapi.com/pricing)).
**(b)** Rate limits are throughput-tiered: entry plans 50–1,000 searches/hour, up to 600,000
searches/hour at the top Cloud 50M tier; only successful searches count against quota (same
source).
**(c)** Latency is not disclosed in absolute terms on the pricing page — only relative speed-
mode multipliers ("2.2× faster," "9.6% faster" versus baseline) are given, with no baseline
number stated. **Gap, explicitly flagged:** whether SerpApi's undisclosed baseline latency is
suitable for a real-time, per-turn agentic decision could not be confirmed from the pricing
page alone; the hourly (not per-second) rate-limit framing could also create bottlenecks for
rapid sequential agentic queries within a single conversation. This would need direct testing
or a sales conversation before being relied upon for a latency-sensitive path.

**Tavily.**
**(a)** Pricing/rate-limit specifics were not disclosed on the fetched marketing page (referred
to a separate pricing page/API docs not directly fetched in this pass) — **flagged as a gap**,
confirm against `tavily.com/pricing` and `docs.tavily.com` directly before finalizing.
**(b)** **Explicitly built for AI agents** — self-described as "the web access layer for AI
agents," with "drop-in integration with leading LLM providers (OpenAI, Anthropic, Groq)"
([tavily.com](https://tavily.com/)).
**(c)** Returns **structured, chunked data**, not raw unprocessed results: "retrieve[s] live
web data, extract[s] relevant content, and return[s] it structured and chunked for models, so
agents reason over facts without hallucinating" — a middle ground between Brave's raw-results
mode and a fully synthesized answer. Distinct endpoints for Search (fast web results),
Extract (clean/structured content for LLMs), Research (an agent for in-depth investigation),
Crawl, and Map. States **"180ms p50" latency and a "99.99% uptime SLA"**, with built-in
safeguards against PII leakage and prompt injection — of the five providers researched, Tavily
publishes the most explicit latency figure and is the most directly positioned for exactly the
"model decides per-turn" agentic pattern Eulen needs (same source).

**Exa.**
**(a)** Pay-as-you-go, no subscription/minimum spend; **$20 in free credits** for new accounts
plus **$10/month** via a free tier. Per-product pricing: **Search $7/1,000 requests, Deep
Search $12–15/1,000, Contents $1/1,000 pages, Answer $5/1,000 requests, Agent
$0.012–$1.00/fixed-effort run** ([exa.ai/pricing](https://exa.ai/pricing)).
**(b)** Standard rate limits are not disclosed on the pricing page; enterprise customers can
negotiate custom QPS and higher per-search result counts (same source) — **flagged as a gap**
for standard-tier latency/throughput planning.
**(c)** Explicitly agent-positioned via a dedicated **Agent API** ("async deep research, list
building, and enrichment"), metered by computation units and tool calls. Returns "token-
efficient page contents," full page text, highlights, summaries, and citations — a neural/
semantic search engine rather than a keyword index, distinct in kind from Brave/Bing's
traditional web-index approach.

**Summary for agentic suitability:** Of the five, **Tavily** is the most explicitly
purpose-built and latency-transparent for a per-turn "model decides whether to search"
pattern (documented 180ms p50, structured-for-LLMs output). **Brave** is a credible
alternative with disclosed per-second throughput and an explicit MCP/RAG positioning, and
offers a genuine raw-results mode distinct from its separate synthesized-Answers tier.
**Exa** is differentiated by neural/semantic search rather than keyword indexing and a
dedicated Agent API, but lacks disclosed standard-tier latency. **SerpApi** is a general-
purpose SERP-scraping service (also the underlying mechanism for the Google Scholar wrapper in
Part 3.7) with undisclosed latency, making its agentic fit unconfirmed without direct testing.
**Bing/Azure has structurally changed** — the classic simple API is retired, and its
replacement is an Azure-platform commitment shaped more like an agent-hosting service than a
raw search API, which is a materially different integration proposition than what "Bing
Search API" would have meant even a year prior.

### 4.3 Architecture question: freshness / staleness of cached scraped content

This is presented as a survey of real technical options, not a decision — matching
`AIMWARE_CONCEPT.md` §4.10.2's requirement that scraped content be cached and shared across
users, which necessarily raises the question of when a cache entry needs re-fetching.

- **Firecrawl's own change-tracking (§4.1c)** is a directly available, already-integrated
  mechanism: snapshot-diffing on re-scrape, with `New`/`Same`/`Changed`/`Removed` status and
  both line-level and field-level diff modes. This gives Eulen a concrete, low-effort way to
  detect staleness *when a re-scrape is triggered* — but it does not itself decide *when* to
  trigger that re-scrape; some separate policy is still needed for that ([docs.firecrawl.dev/features/change-tracking](https://docs.firecrawl.dev/features/change-tracking)).
- **Standard HTTP caching semantics** — `ETag`/`If-None-Match` and `Last-Modified`/
  `If-Modified-Since` conditional GETs, plus `Cache-Control` directives (`max-age`, `no-cache`,
  `must-revalidate`) — are the general web-standard mechanism for a server to tell a client
  whether cached content is still valid, without re-transferring the full page, per the HTTP
  caching specification (RFC 9111). A crawler can issue a cheap conditional request to check
  for changes before deciding whether a full re-scrape/re-index is warranted.
- **TTL-based expiry** — a simpler, widely-used pattern independent of what the origin server
  discloses: treat any cached entry as stale after a fixed or content-type-dependent duration
  (e.g., news content re-checked far more often than a static reference page), forcing
  re-fetch regardless of server-side caching headers. This is the simplest to implement and
  the least precise.
- **Sitemap `changefreq`/`lastmod` signals** — where a site publishes an XML sitemap, the
  `lastmod` field (and, less reliably, the informational `changefreq` hint) gives a
  site-declared signal for re-crawl scheduling, though `lastmod` accuracy varies widely by
  site and cannot be trusted as authoritative on its own.
- **Hybrid approaches** (used by production web-scale crawlers generally, e.g. Googlebot's
  publicly-described crawl-scheduling model) combine several of the above: an estimated
  change-frequency prior per URL/domain (learned from observed history), refined by
  conditional-GET/ETag checks, with TTL as a fallback ceiling for pages with no other signal.

**None of these is a decision for this document to make** — Firecrawl's change-tracking gives
Eulen a ready-made diffing primitive; the remaining question (what triggers a re-check, and
on what cadence per content type) is an open implementation choice for the backend design
phase.

### 4.4 Architecture question: source verification / credibility

The competitive research already on file documents this as a real, unresolved weakness across
the category. Specifically:

- **SciSpace** has documented user reports of **predatory-journal papers surfacing in
  recommendations**, broken links, and no journal-quality (Q1–Q4) or methodology filters — a
  concrete, user-observed gap against Consensus specifically on source trustworthiness
  (`docs/evaluations/competitors/SCISPACE_RESEARCH.md`, line 244).
- **Consensus**'s counter-approach, already documented in `docs/evaluations/competitors/CONSENSUS_RESEARCH.md` (lines
  155–162, 249), is a three-step retrieval/ranking pipeline: (1) hybrid semantic + keyword
  (BM25) relevance scan; (2) **quality re-ranking** of the top ~1,500 candidates using
  "quality signals" — recency, citation count, journal impact — layered on top of raw
  relevance; (3) final ranking of the top 20 results, described as reflecting "both relevance
  and rigor." Retracted papers are excluded from analysis/summary generation entirely (not
  merely down-ranked), and flagged with a distinct badge where they do surface in raw search.
- **Perplexity**, by contrast, has no confirmed, publicly-documented "freshness scoring" or
  "credibility scoring" mechanism beyond general "reads hundreds of sources" marketing
  framing — an independent reviewer noted it sometimes cites low-authority sources (e.g. a
  Reddit thread) on niche technical queries without flagging them as informal/user-generated
  (`docs/evaluations/competitors/PERPLEXITY_RESEARCH.md`, lines 159–161) — the absence of a disclosed mechanism, not a
  confirmed absence of one.

Beyond what the prior competitive research already covers, this pass verified the following
concrete, real mechanisms a backend could build on:

- **Retraction detection — Crossref/Retraction Watch (verified, free, live).** As documented
  in §3.3, Crossref acquired and freely publishes the Retraction Watch database: retractions
  are queryable live via `https://api.crossref.org/v1/works?filter=update-type:retraction`, or
  downloadable as a full CSV, updated every working day
  ([crossref.org — Retraction Watch](https://www.crossref.org/documentation/retrieve-metadata/retraction-watch/)).
  This is a directly usable, no-cost, no-negotiation mechanism for exactly the "exclude/flag
  retracted papers" pattern Consensus and Elicit both already implement.
- **Journal-legitimacy positive-listing — DOAJ (verified, free).** As documented in §3.5, DOAJ
  membership itself functions as a vetting signal — journals must meet DOAJ's editorial and
  transparency criteria for inclusion. This is a usable *positive* signal (a journal in DOAJ
  has passed a vetting bar), though absence from DOAJ does not itself prove predatory status.
- **Predatory-journal blocklists — fragmented, and mostly not API-accessible.**
  **Observed:** Beall's List, the original predatory-journal blocklist, was taken down by its
  original author in January 2017; a community-maintained successor at beallslists.com
  continues informal updates (most recently confirmed active August 2026 in the source
  consulted). **Cabells' "Predatory Reports"** is the main commercial successor —
  launched June 2017, exceeded 13,000 listed journals by February 2020 — but is
  **subscription-only**, and no API access was confirmed or found in this research
  ([researchramp.com — Beall's List 2026](https://researchramp.com/bealls-list-2026-what-it.html);
  [en.wikipedia.org/wiki/Cabells'_Predatory_Reports](https://en.wikipedia.org/wiki/Cabells%27_Predatory_Reports)).
  **No free, live, API-accessible predatory-journal blocklist was found** in this research —
  this is a real gap: unlike retraction data (Crossref, free, live API) or open-access
  legitimacy (DOAJ, free, live API), predatory-journal detection currently has no equivalent
  free programmatic source; a production system would likely need to combine DOAJ-membership
  as a positive signal, citation-count/journal-impact-style heuristics (as Consensus does),
  and possibly a paid Cabells subscription if precise predatory-flagging is required — none of
  which is a decision this document makes.
- **Journal-impact / citation-based quality signals** — the general mechanism Consensus's
  quality re-ranking uses (recency, citation count, journal impact) is buildable directly from
  data already available in this research: citation counts are present in Semantic Scholar
  (§3.1), OpenAlex (§3.2), and Crossref (§3.3) responses without any additional paid service;
  journal-impact-style signals would need a separate source (e.g. Scopus's CiteScore, which
  itself sits behind Scopus's non-commercial-only free tier per §2.4) — not independently
  verified as a standalone free API in this research pass, flagged as a gap rather than
  assumed.

**Summary, not a recommendation:** a credible, mostly-free architecture is assemblable from
verified pieces already covered in this document — Crossref/Retraction Watch for retraction
exclusion, DOAJ for open-access journal legitimacy, and citation-count fields already present
in Semantic Scholar/OpenAlex/Crossref responses for relevance-vs-rigor re-ranking in the
Consensus style — but a dedicated predatory-journal blocklist with free API access does not
appear to exist; that gap would need either a paid Cabells subscription, a heuristic proxy
built from the signals above, or acceptance of the gap as a known limitation, and choosing
among those is an open design decision for the founders/engineering team, not resolved here.

---

## Sources consulted (primary sources only; full inline citations appear throughout)

- https://docs.elicit.com/, https://docs.elicit.com/openapi.json, https://support.elicit.com/en/articles/14758040-elicit-s-source-for-papers, https://elicit.com/blog/the-elicit-api-and-mcp-powering-autonomous-research-engines
- https://www.ncbi.nlm.nih.gov/books/NBK25497/, https://pmc.ncbi.nlm.nih.gov/tools/openftlist/, https://pypi.org/project/biopython/
- https://info.arxiv.org/help/api, https://info.arxiv.org/help/api/tou.html, https://libraries.io/pypi/arxiv, https://github.com/lukasschwab/arxiv.py
- https://labs.ithaka.org/projects/text-mining/, https://support.jstor.org/hc/en-us/articles/32487330092695, https://about.jstor.org/terms/text-analysis-support
- https://dev.elsevier.com/, https://dev.elsevier.com/api_key_settings.html, https://dev.elsevier.com/sd_apis.html, https://www.elsevier.com/about/policies-and-standards/text-and-data-mining, https://pypi.org/project/pybliometrics/
- https://developer.ieee.org/docs, https://developer.ieee.org/apps/tos
- https://dev.springernature.com/, https://datasolutions.springernature.com/products/open-access/, https://datasolutions.springernature.com/products/tdm/, https://github.com/springernature/springernature_api_client
- https://www.semanticscholar.org/product/api, https://www.semanticscholar.org/product/api/license, https://github.com/allenai/s2-folks, https://pypi.org/project/semanticscholar/
- https://help.openalex.org/, https://blog.openalex.org/openalex-api-new-features-and-usage-based-pricing/, https://github.com/J535D165/pyalex
- https://www.crossref.org/documentation/retrieve-metadata/rest-api/, https://www.crossref.org/documentation/retrieve-metadata/retraction-watch/, https://github.com/sckott/habanero
- https://core.ac.uk/services/api, https://github.com/oacore/pyoacore
- https://doaj.org/api/docs, https://blog.doaj.org/2025/06/15/how-i-use-doaj-metadata-in-my-work-and-research/
- https://api.biorxiv.org/, https://blog.dhimmel.com/biorxiv-licenses/
- https://scholar.google.com/robots.txt, https://policies.google.com/terms, https://pypi.org/project/scholarly/, https://serpapi.com/pricing
- https://developers.google.com/books/docs/v1/using
- https://openlibrary.org/developers/api, https://pypi.org/project/internetarchive/
- https://eric.ed.gov/?copyright
- https://help.openstax.org/s/article/Commercial-use-under-the-Creative-Commons-License
- https://emarefa.net/
- https://docs.firecrawl.dev/introduction, https://docs.firecrawl.dev/api-reference/endpoint/search, https://docs.firecrawl.dev/features/change-tracking, https://www.firecrawl.dev/pricing
- https://brave.com/search/api/, https://tavily.com/, https://exa.ai/pricing
- https://learn.microsoft.com/en-us/lifecycle/announcements/bing-search-api-retirement
- https://researchramp.com/bealls-list-2026-what-it.html, https://en.wikipedia.org/wiki/Cabells%27_Predatory_Reports
- `docs/evaluations/competitors/ELICIT_RESEARCH.md`, `docs/evaluations/competitors/CONSENSUS_RESEARCH.md`, `docs/evaluations/competitors/SCISPACE_RESEARCH.md`, `docs/evaluations/competitors/PERPLEXITY_RESEARCH.md` (this repository's prior competitive research, cited where their findings inform Part 4.4)
