# Competitive Research: Perplexity (perplexity.ai)

> Research conducted via WebSearch and WebFetch. Direct WebFetch of perplexity.ai's
> own domain (homepage, pricing page, help center, hub blog) consistently returned
> HTTP 403 Forbidden — the marketing site appears to actively block automated
> fetchers. All findings below are therefore sourced through **secondary sources**:
> independent reviews, comparison sites, tech press coverage, and pricing-tracker
> sites that themselves cite or screenshot the primary site, plus one successful
> proxied fetch of the Deep Research blog post. Every claim is labeled as an
> **Observed fact** (with the citing URL) or a **Reasonable inference**. Where
> multiple secondary sources disagreed (this happened repeatedly on pricing/limits),
> that disagreement is flagged explicitly rather than silently resolved.

---

## 1. Overview & Positioning

**Observed fact:** Perplexity is positioned across sources as an "AI answer engine" / conversational search product that answers questions directly with cited sources, rather than returning a list of links like traditional search engines. ([toolchase.com](https://toolchase.com/blog/how-to-use-perplexity/))

**Observed fact:** The product has expanded well beyond search into a broader productivity/agentic suite: Deep Research (multi-step autonomous research reports), Labs (report/app/dashboard generation), Spaces (project workspaces), Pages (publishable articles), an agentic browser (Comet), a mobile voice Assistant, and a shopping/commerce layer ("Buy with Pro"). This is a materially different product footprint than "a chatbot with citations" — it now spans search, research automation, content publishing, browsing, and commerce. ([geeksforgeeks.org](https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/), [perplexity.ai/hub/blog/introducing-perplexity-labs](https://www.perplexity.ai/hub/blog/introducing-perplexity-labs))

**Observed fact:** In the Deep Research launch post, Perplexity frames its mission in explicitly democratizing terms — "We believe everyone should have access to powerful research tools" — positioning expert-level research capability as something previously gated behind human analyst labor and now made instant and free/cheap. ([perplexity.ai/hub/blog/introducing-perplexity-deep-research](https://www.perplexity.ai/hub/blog/introducing-perplexity-deep-research), fetched via proxy)

**Reasonable inference:** Perplexity's core value proposition has shifted from "faster/better search" to "an agent that does cognitive labor for you and shows its work" — the throughline across Deep Research, Labs, and Comet is delegation of multi-step tasks, with citations/sources as the trust mechanism that differentiates it from a plain chatbot.

**Observed fact:** Perplexity is embroiled in litigation from major publishers (Amazon, The New York Times among those cited) alleging unauthorized scraping, copyright infringement, and trademark violations — a reputational and legal risk baked into its "answer engine" model of consuming third-party content. ([search result summary](https://toolkitbyai.com/perplexity-ai-review/) — exact source URL not individually verified, treat as a claim requiring further verification if load-bearing)

---

## 2. Audience & Messaging

**Observed fact:** Perplexity explicitly targets students, founders, marketers, and journalists as core audiences, per third-party positioning analysis. ([optimove.com](https://www.optimove.com/resources/ai-marketing-tools/perplexity))

**Observed fact:** Perplexity runs a **Campus Strategist Program** — a student-ambassador marketing model where selected students receive a marketing budget, mentorship, and Perplexity vouchers/merch, and run campus events and outreach to drive adoption. ([perplexity.ai/hub/blog/perplexity-s-2024-campus-strategist-program](https://www.perplexity.ai/hub/blog/perplexity-s-2024-campus-strategist-program), [perplexity.ai/campus-partners](https://www.perplexity.ai/campus-partners))

**Reasonable inference (per secondary commentary):** The student targeting is strategic rather than incidental — students are viewed as high-adoption, high-influence early users whose habits (formed during school) are expected to carry into paid, professional usage after graduation. This is a stated rationale in commentary pieces analyzing the strategy, not confirmed in Perplexity's own words. ([pampermenetwork.com summary](https://www.pampermenetwork.com/index.php?option=com_alphauserpoints&view=creatormanager&layout=detailblogfeed&id=5919&lang=en))

**Observed fact:** A dedicated **Education Pro** tier ($10/month, verified student/educator pricing) exists as of 2026, distinct from standard Pro — a direct pricing lever aimed at the academic segment. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026), [eesel.ai](https://www.eesel.ai/blog/perplexity-pricing) — both corroborate this tier, though exact feature scope differs slightly between the two, see §10)

**Observed fact (concerning signal for the academic market):** An open letter from an educator (Marc Watkins) criticizing Perplexity's positioning toward students exists and is indexed publicly, suggesting some friction/criticism from the education community regarding how the tool is marketed into academic settings (e.g., concerns about academic integrity). Content of the letter was not independently fetched; flagging its existence as a signal only. ([marcwatkins.substack.com](https://marcwatkins.substack.com/p/an-open-letter-to-perplexity-ai))

---

## 3. UX & User Journey

**Observed fact:** The atomic unit of interaction is a **"Thread"** — a full back-and-forth conversation starting from an initial query, including all follow-ups. Threads are automatically saved and organized in a **"Library"** (accessible via a left-nav on desktop, bottom nav on mobile). Users can rename a thread by clicking its title. ([scribd.com summary](https://www.scribd.com/document/975522051/How-to-Use-Threads-in-Perplexity))

**Observed fact:** After each answer, Perplexity surfaces **3–5 auto-generated follow-up question suggestions** ("chips") below the response. Each is a single tap into the query composer, letting users iterate without re-typing or rephrasing. This is described by a UX teardown as a low-friction mechanism to keep users researching deeper into a topic rather than leaving after one answer. ([wisechecker.com](https://wisechecker.com/disable-auto-suggested-follow-up-questions-perplexity/), [aiuxplayground.com](https://aiuxplayground.com/teardowns/perplexity/output/))

**Observed fact:** Related/adjacent threads can be grouped into **Collections** (the older, simpler organizing unit) — distinct from Spaces (see §5). ([scribd.com](https://www.scribd.com/document/975522051/How-to-Use-Threads-in-Perplexity))

**Observed fact:** Citation UX (per a dedicated UX-teardown site, "AI UX Playground," analyzing Perplexity specifically): a horizontal source strip of cards (favicon, title, source number) sits above/alongside the answer; inline numbered citation markers appear at the end of claims; hovering/tapping a number reveals a preview card with source title, domain, snippet, and a click-through link — verification without leaving the answer. A separate "Reviewed sources" tab sits beside "Answer" and "Images" tabs so users can audit sourcing without navigating away. ([aiuxplayground.com/teardowns/perplexity/citations](https://aiuxplayground.com/teardowns/perplexity/citations/), [aiuxplayground.com/gallery/perplexity-citations](https://www.aiuxplayground.com/gallery/perplexity-citations/))

**Observed fact:** Perplexity exposes structured negative-feedback options on answers — thumbs-down chips including "Out of date," "Inaccurate," "Wrong sources," "Too long," "Too short." Notably, "Wrong sources" is separated from generic "Inaccurate," letting Perplexity triage citation-attribution failures distinctly from factual errors. ([aiuxplayground.com](https://aiuxplayground.com/teardowns/perplexity/output/)) — **Reasonable inference:** this granularity in feedback taxonomy suggests citation fidelity is treated internally as a distinct failure mode worth separately tracking, not lumped in with general answer quality.

**Observed fact:** A voice-first mobile experience ("Perplexity Assistant" on Android, "Voice Assistant" on iOS) layers on top of the same search/answer core: as the AI speaks an answer, live web search results and source links appear on-screen simultaneously, and the user can interrupt mid-answer to redirect the conversation by voice (iOS specifically supports barge-in interruption). Android's assistant additionally supports "Live View" (camera-based queries) and "On-Screen Context" (acting on whatever is currently displayed on the user's screen). ([perplexity.ai/help-center — iOS](https://www.perplexity.ai/help-center/en/articles/11132456-how-to-use-the-perplexity-voice-assistant-for-ios), [perplexity.ai/help-center — Android](https://www.perplexity.ai/help-center/en/articles/10450852-how-to-use-the-perplexity-android-assistant), [firstaimovers.com](https://www.firstaimovers.com/p/perplexity-voice-mode))

**Note on unverifiable areas:** I was unable to directly fetch the live homepage, so I cannot independently confirm the exact first-touch landing page headline/CTA copy. Everything about first-touch messaging in this report is inferred from Deep Research/Labs launch-post language and third-party descriptions, not the current homepage itself — flagged explicitly as a gap rather than fabricated.

---

## 4. Terminology & Tone of Voice

**Observed fact (from the Deep Research launch post):** The house style favors plain, benefit-first language over jargon — e.g. "save you hours of time," "dozens of searches," "hundreds of sources," rather than describing the underlying retrieval/reasoning architecture. Performance is asserted using named public benchmarks quoted as credibility markers (e.g., accuracy scores on "Humanity's Last Exam" and "SimpleQA"), a distinctly technical/credibility-flexing register embedded within otherwise accessible copy. ([perplexity.ai/hub/blog/introducing-perplexity-deep-research](https://www.perplexity.ai/hub/blog/introducing-perplexity-deep-research))

**Observed fact:** Core in-product terminology set (as consistently used across help articles and third-party guides): **Thread** (one conversation), **Library** (saved thread archive), **Collection**/**Space** (a grouped, persistent project workspace), **Focus** or **Focus Mode** (a search-scope selector: Web, Academic, Social, Writing, Finance, etc.), **Pro Search** (the enhanced multi-step query mode available beyond the free tier's basic answers), **Deep Research** (autonomous multi-source report mode), **Labs** (longer-running project/app/report builder), **Pages** (a publishable article format), **Memory** (the personalization/preference-recall layer). ([multiple sources](https://www.glbgpt.com/hub/what-are-the-different-focus-modes-in-perplexity-ai-full-guide-2025/), [scribd.com](https://www.scribd.com/document/975522051/How-to-Use-Threads-in-Perplexity))

**Reasonable inference:** The terminology is deliberately drawn from familiar, non-technical metaphors — "Thread," "Library," "Space," "Page" — mapping AI research/chat interactions onto document/workspace concepts users already understand (word processing, forum threads, bookmarking), rather than AI-native jargon. This lowers the conceptual barrier to entry for non-technical users, including students and journalists.

**Observed fact:** Marketing/support copy repeatedly frames capability upgrades as unlocking human-labor-equivalent time savings ("what would previously have taken days," "tasks requiring human experts many hours," reduced to minutes) — a consistent time-compression framing device used across both the Deep Research and Labs launch language. ([geeksforgeeks.org](https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/), [mlq.ai](https://mlq.ai/news/perplexity-labs-launches-ai-powered-workspace-to-transform-ideas-into-apps-and-reports/))

---

## 5. Features, Capabilities & Tools (exhaustive)

### 5.1 Core Search / Answer Engine
- **Observed fact:** Default conversational Q&A with inline numbered citations; breaks a query into sub-questions, searches the web, and synthesizes a cited answer. ([sureprompts.com](https://sureprompts.com/blog/how-to-use-perplexity))
- **Observed fact:** A **"Best" auto-routing mode** picks an underlying model automatically for free-tier users; Pro unlocks manual model selection. ([firstaimovers.com](https://www.firstaimovers.com/p/perplexity-ai-models-2025-guide) — see §6 for full model list, which varied across sources)

### 5.2 Focus Modes
- **Observed fact:** Named Focus modes include **Web, Academic, Social, Writing, Finance**, and others (sources vary on the complete list — one source lists "Web, Academic, Social, Pro Search, Labs, Finance" as if Pro Search/Labs were focus modes rather than separate features, indicating some conflation/inconsistency even among third-party explainer sites). ([glbgpt.com](https://www.glbgpt.com/hub/what-are-the-different-focus-modes-in-perplexity-ai-full-guide-2025/))
- **Observed fact — Academic focus specifically:** Restricts retrieval toward peer-reviewed journals and academic repositories (PubMed, arXiv, Google Scholar, Semantic Scholar, major journal publishers) rather than the general web. Can be combined with natural-language constraints in the same query (e.g., date ranges). ([pageon.ai](https://www.pageon.ai/blog/perplexity-academic-mode-sources-only-peer-reviewed-papers))
- **Observed limitation (important for Eulen's RAG design):** Academic mode does **not** guarantee peer-review exclusivity — secondary/non-peer-reviewed sources can still surface, and users are advised to manually verify source type before citing in formal academic work. Perplexity also cannot retrieve paywalled content with no open-access mirror, a hard retrieval ceiling regardless of mode. ([pageon.ai](https://www.pageon.ai/blog/perplexity-academic-mode-sources-only-peer-reviewed-papers))

### 5.3 Deep Research
- **Observed fact:** Performs an iterative, autonomous multi-pass research process — described as roughly 3–5 sequential searches that refine the query as gaps in available data are discovered, reading "hundreds of sources," and producing a structured synthesized report with citations, in a stated 2–4 minutes. ([geeksforgeeks.org](https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/), [perplexity.ai/hub/blog/introducing-perplexity-deep-research](https://www.perplexity.ai/hub/blog/introducing-perplexity-deep-research))
- **Observed fact:** Output can be exported to PDF/document, or converted into a shareable "Perplexity Page." ([geeksforgeeks.org](https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/))
- **Observed fact (benchmark claims, self-reported):** 21.1% accuracy on "Humanity's Last Exam" (a 3,000+ question expert-level benchmark) and 93.9% on SimpleQA factuality testing, per the launch blog post — self-reported numbers, not independently re-verified in this research pass. ([perplexity.ai/hub/blog/introducing-perplexity-deep-research](https://www.perplexity.ai/hub/blog/introducing-perplexity-deep-research))
- **Observed fact — usage caps (sources disagree, both cited for transparency):** One source states free-tier gets 5 Deep Research queries/day and Pro gets 500/day. ([geeksforgeeks.org summary](https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/) citing figures from a review). A separate pricing-focused source states Pro gets "20 Deep Research/day." ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) These numbers are materially inconsistent across secondary sources — **treat exact Deep Research quotas as unverified**; only the tiering (free = small daily cap, Pro = much larger cap, Enterprise = largest) is consistently corroborated.

### 5.4 Labs
- **Observed fact:** Launched as a Pro-tier feature that combines web search, code execution/generation, and image/chart creation to produce longer-running deliverables (10+ minutes of autonomous work) — reports, spreadsheets, dashboards, and simple web apps/mini-apps from a single prompt. ([dev.to](https://dev.to/socialsavvy30/perplexity-labs-launches-ai-tool-for-dashboards-reports-apps-25jb), [perplexity.ai/hub/blog/introducing-perplexity-labs](https://www.perplexity.ai/hub/blog/introducing-perplexity-labs), [mlq.ai](https://mlq.ai/news/perplexity-labs-launches-ai-powered-workspace-to-transform-ideas-into-apps-and-reports/))
- **Observed fact:** Explicitly positioned as the "longer/heavier" sibling to Deep Research — Deep Research is framed as the fastest path to a comprehensive answer (3–4 min), while Labs is for when the user wants to leverage additional tooling like file generation and mini-app creation and is willing to wait 10+ minutes. ([mlq.ai](https://mlq.ai/news/perplexity-labs-launches-ai-powered-workspace-to-transform-ideas-into-apps-and-reports/))
- **Observed fact:** Available on web, iOS, Android at launch, with Mac/Windows desktop versions announced as forthcoming. ([dev.to](https://dev.to/socialsavvy30/perplexity-labs-launches-ai-tool-for-dashboards-reports-apps-25jb))

### 5.5 Spaces (formerly "Collections")
- **Observed fact:** Spaces are project/topic-scoped collaboration hubs. Collections were automatically migrated into Spaces when the feature launched, i.e., Spaces is presented as a strict superset/evolution, not a parallel feature. ([airespo.com](https://airespo.com/resources/perplexity-spaces-explained-in-depth/))
- **Observed fact:** Within a Space, users can search across both uploaded files and web sources simultaneously, and collaborators can add new threads, upload files, and contribute to a shared, ongoing project context. ([airespo.com](https://airespo.com/resources/perplexity-spaces-explained-in-depth/))
- **Observed fact (recent addition):** Spaces now build and retain **memory** from interactions within that Space specifically, becoming more personalized/useful to that project the more it is used — i.e., memory is scoped per-Space, not only per-user-globally. ([airespo.com](https://airespo.com/resources/perplexity-spaces-explained-in-depth/))

### 5.6 Pages
- **Observed fact:** Converts research/chat output into a structured, publicly shareable article — sectioned with headers, inline citations, customizable tone, rearrangeable sections, and support for generated visuals, personal image uploads, or sourced online images. Publishable with one click and shareable to X, WhatsApp, Facebook, or via direct link, into a public library of user-generated Pages. ([writingmate.ai](https://writingmate.ai/blog/how-to-create-and-read-perplexity-pages), [howtogeek.com](https://www.howtogeek.com/perplexity-ais-pages-lets-you-polish-and-publish-your-queries-but-who-is-it-for/), [venturebeat.com](https://venturebeat.com/ai/perplexity-goes-beyond-ai-search-launches-publishing-platform-pages))
- **Observed fact (workflow change noted by a 2026-dated source):** The originally separate "Create a Page" entry point has reportedly been removed in favor of a "Convert to Page" action applied to an existing chat/thread — suggesting Perplexity folded Pages creation into the natural end of a research thread rather than treating it as a standalone destination. ([gptprompts.ai](https://gptprompts.ai/perplexity-pages-guide)) — flagged as a single-source claim, not independently corroborated.
- **Observed limitation:** A source dated 2026 explicitly frames Pages as **not exportable** ("Articles You Can't Export") — suggesting content may be locked to Perplexity's publishing surface rather than portable to external CMS/document formats. ([qwe.edu.pl](https://www.qwe.edu.pl/tutorial/perplexity-ai-pages-create-articles/)) — single-source claim, flagged for verification.

### 5.7 Comet (agentic browser)
- **Observed fact:** Comet is a Chromium-based AI-native browser with a built-in agentic assistant ("Comet Assistant") that can read/act across open tabs, email, and calendars — not just answering questions but performing actions (navigating sites, filling forms, comparison shopping, booking, scheduling) on the user's behalf. ([seraphicsecurity.com](https://seraphicsecurity.com/learn/ai-browser/perplexity-comet-browser-key-features-reviews-and-security-tips/), [usaii.org](https://www.usaii.org/ai-insights/perplexity-comet-in-action-real-examples-of-ai-browser-assistance))
- **Observed fact:** Maintains context across tabs and sessions; supports multi-step workflow execution with minimal manual clicking. Mobile (Android) version adds voice interaction for querying across open tabs. ([alternativeto.net](https://alternativeto.net/news/2025/11/perplexity-brings-its-agentic-web-browser-comet-to-android-with-voice-and-other-ai-features)) — "privacy-first" claims (local processing by default, external access only on opt-in trigger) are stated by a secondary source and not independently verified against Perplexity's own privacy documentation. ([seraphicsecurity.com](https://seraphicsecurity.com/learn/ai-browser/perplexity-comet-browser-key-features-reviews-and-security-tips/))

### 5.8 Comet Plus
- **Observed fact:** A separate $5/month standalone subscription (launched ~October 1, 2025) giving users/AI access to premium journalism from partnered publishers (CNN, Washington Post, Condé Nast titles, Fortune, Le Figaro, Le Monde, LA Times, and others). Included at no extra cost for Pro and Max subscribers. Publishers reportedly receive an 80% revenue share from a stated initial $42.5M pool, compensated across three vectors: direct human engagement, AI-driven interaction, and use in model training. ([axios.com](https://www.axios.com/2025/08/26/perplexity-comet-plus-subscription), [pressgazette.co.uk](https://pressgazette.co.uk/news/perplexity-launches-ai-subscription-revenue-share-scheme-for-publishers/), [perplexity.ai/hub/blog/introducing-comet-plus](https://www.perplexity.ai/hub/blog/introducing-comet-plus))
- **Reasonable inference:** This is Perplexity's response to publisher-lawsuit pressure (see §1) — converting an adversarial scraping relationship into a paid, revenue-shared content-licensing relationship, bundled as a retention perk for its higher subscription tiers.

### 5.9 Memory
- **Observed fact:** A cross-model personalization layer drawing on two sources — "Memories" (explicit preferences/interests the user shares) and "Search history" (past Q&A used as context for new answers). Instead of using history purely as training data, Perplexity retrieves relevant memory context at query time to shape the current answer (a RAG-style approach to personalization, not fine-tuning). ([supermemory.ai](https://supermemory.ai/blog/how-perplexity-memory-works/), [perplexity.ai/hub/blog/introducing-ai-assistants-with-memory](https://www.perplexity.ai/hub/blog/introducing-ai-assistants-with-memory))
- **Observed fact:** Memory persists across model switches — a user changing the underlying model mid-use does not lose accumulated personalization context. Full user control exists: view/delete/disable at any time via Settings → Memory, with separate toggles for "referencing past searches" vs. "saving simple details from sessions." Incognito mode disables both memory and search history automatically. A distinct "Memory for Enterprise Organizations" article exists, implying org-level memory controls/policies exist separately from individual settings. ([supermemory.ai](https://supermemory.ai/blog/how-perplexity-memory-works/), [perplexity.ai/help-center — Memory for Enterprise](https://www.perplexity.ai/help-center/en/articles/13654357-memory-for-enterprise-organizations))
- **Observed fact:** Memory is now also scoped per-Space (see §5.5), i.e. there appear to be at least two memory scopes in the product: global user memory, and project/Space-local memory.

### 5.10 Shopping / Commerce
- **Observed fact:** "Buy with Pro" lets U.S. Pro subscribers complete purchases for select products from select merchants directly inside Perplexity (web/app), with securely stored shipping/billing info for one-click checkout, and free shipping on qualifying orders. ([thecuberesearch.com](https://thecuberesearch.com/perplexity-buy-with-pro-launches-new-era-ecommerce/), [perplexity.ai/hub/blog/shop-like-a-pro](https://www.perplexity.ai/hub/blog/shop-like-a-pro))
- **Observed fact:** A parallel free **Merchant Program** offers retailers increased search visibility, one-click-checkout integration, free API access, and analytics dashboards — notably with **zero fees/commissions/listing charges**, explicitly contrasted against a competitor's (ChatGPT's) reported 4% transaction fee. ([folio3.ai](https://www.folio3.ai/ai-pulse/perplexity-launches-ai-shopping-assistant-challenge-google-amazon))
- **Observed fact:** "Snap to Shop" — a visual search feature letting users photograph a physical item to find similar products for purchase. ([hypotenuse.ai](https://www.hypotenuse.ai/blog/perplexity-shop-like-a-pro-what-it-is-and-ways-to-gain-visibility))
- **Reasonable inference:** Shopping/commerce is far outside anything relevant to Eulen's scope, but is included here per the assignment's "go beyond the obvious" instruction. Not further analyzed for Eulen relevance.

### 5.11 File Upload / Attachments
- **Observed fact (single source, pricing-focused, numbers not independently corroborated elsewhere):** Pro tier reportedly supports file uploads up to 50 files at up to 50MB each; Enterprise Pro reportedly supports up to 15,000 file uploads total (org-wide); Enterprise Max reportedly extends to 5,000 files/Space and 10,000/user "repository." Free tier is not stated to have file upload in this source. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) — flagged as single-source and possibly imprecise; treat as directional only.

### 5.12 API / Developer Surface
- **Observed fact:** A separate developer product, **Sonar API**, is priced independently from consumer plans on a token/request basis (figures varied across sources — see §10). A dedicated Search API is also referenced at a flat per-request rate in one source. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026))
- **Reasonable inference:** The API is a distinct developer-facing product line, not deeply integrated into the consumer UX being researched here; treated as out of scope for deep UX analysis per the assignment's framing (relevant to UX only tangentially).

---

## 6. AI / Model Capabilities

**Observed fact (model roster, sources vary somewhat, likely reflecting different snapshot dates through 2026 as models were swapped):**
- Free tier: an automatic **"Best"** mode that silently selects an appropriate underlying model per query — the user does not choose. ([firstaimovers.com](https://www.firstaimovers.com/p/perplexity-ai-models-2025-guide))
- Pro tier: manual model selection unlocked, with named options cited across sources including **GPT-5.1/5.2, Claude Opus 4.5/4.6, Claude Sonnet 4.6, Gemini 3 Pro/3.1 Pro/3 Flash, Grok 4.1, and Perplexity's own "Sonar" model**. ([toolchase.com](https://toolchase.com/blog/how-to-use-perplexity/) and [firstaimovers.com](https://www.firstaimovers.com/p/perplexity-ai-models-2025-guide) both list overlapping but not identical rosters — treat exact current model list as a moving target that should be re-verified at implementation time, not treated as fixed)
- Max tier: framed by one source as providing access to "**Perplexity Computer** — an agentic AI system that orchestrates 19 different AI models," plus priority access to top-of-line models like OpenAI's o3-pro/GPT-5 Thinking tier and Claude Opus. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) — this "orchestrates 19 models" framing appeared in only one secondary source and could not be corroborated against a primary Perplexity page; **flagged as unverified and possibly marketing paraphrase rather than a precise product description.**

**Observed fact:** There is no evidence in any source consulted of a **user-facing "reasoning effort" or "thinking budget" toggle** analogous to Eulen's planned Low/Medium/High reasoning-temperature control. Model *choice* is the exposed lever (pick GPT-5 Thinking vs. a faster model), not a separate reasoning-intensity dial layered on top of one fixed model. **This is a meaningful structural difference worth noting for Eulen's design** (see §15).

**Observed fact:** No evidence of a "multi-model council" or ensemble-deliberation feature (i.e., no equivalent found to what the assignment brief calls "Model Council" for other competitors) was found for Perplexity specifically — model selection is single-model-at-a-time per query, not a deliberation/voting mechanism across models. This absence is noted because the assignment explicitly asked to check for it; nothing surfaced in any search performed.

**Observed fact:** Citation/source handling is treated as a core "AI capability" differentiator in reviews, not merely a UI feature — Perplexity is credited by one comparative review with the **lowest citation error rate among major AI tools tested, at 37%**, versus a reported 67% for ChatGPT Search in the same comparison. The same source cautions this still means "spot-checking is mandatory" and that accuracy visibly degrades on thin/contested topics (niche subjects, historically disputed events, fast-moving news where cached results lag). ([toolkitbyai.com](https://toolkitbyai.com/perplexity-ai-review/)) — single comparative-review source; treat the specific percentages as that reviewer's own testing methodology, not an industry-audited figure.

**Observed fact (hallucination caveat, same class of source):** Reviewers report cases where Perplexity confidently cites a source that, on inspection, says something subtly different from what Perplexity's answer claimed — i.e., citation presence does not guarantee citation accuracy, and the visual authority of a citation can make an incorrect answer feel more trustworthy than it is ("citations lower your guard"). ([toolkitbyai.com](https://toolkitbyai.com/perplexity-ai-review/), [datastudios.org](https://www.datastudios.org/post/does-perplexity-hallucinate-less-than-chatgpt-when-searching-the-web-reliability-and-fact-checking))

---

## 7. Search, Discovery, Retrieval & Source Infrastructure

**Observed fact:** Core retrieval process, per multiple explainer sources: decompose the query → search the live web → read/rank candidate sources → synthesize a cited answer. This applies to the standard Q&A mode; Deep Research and Labs layer iterative/multi-pass search loops on top of this same base mechanism. ([sureprompts.com](https://sureprompts.com/blog/how-to-use-perplexity))

**Observed fact:** Focus modes act as retrieval-scope filters (see §5.2) — Academic mode targets scholarly repositories, Finance mode presumably targets financial data sources (not independently detailed in sources consulted), Social mode presumably targets social platforms.

**Observed hard limitation (consistently corroborated across two independent sources):** Perplexity **cannot access paywalled content** with no open-access equivalent — this is a structural retrieval ceiling that applies even in Academic focus mode, meaning key papers behind a journal paywall with no open-access mirror are simply unavailable to the system regardless of mode. ([pageon.ai](https://www.pageon.ai/blog/perplexity-academic-mode-sources-only-peer-reviewed-papers), [toolkitbyai.com](https://toolkitbyai.com/perplexity-ai-review/) — the latter notes Perplexity "doesn't reference paywalled articles, including those from Google Scholar")

**Observed fact — freshness/credibility handling:** No source consulted described an explicit, named "freshness scoring" or "credibility scoring" mechanism in detail; what is corroborated is only the citation-error-rate comparative claim in §6 and the general "reads hundreds of sources" framing in Deep Research marketing copy. **This is a gap in available public information, not a confirmed absence of such a mechanism** — flagged rather than guessed at.

**Observed fact — source citation hygiene weakness:** A reviewer notes Perplexity sometimes cites low-authority sources (e.g., a Reddit thread or forum post) on niche technical queries without flagging that the source is informal/user-generated rather than authoritative — described as "a citation hygiene issue rather than an outright hallucination." ([toolkitbyai.com](https://toolkitbyai.com/perplexity-ai-review/))

---

## 8. Integrations & External Sources

**Observed fact:** Academic-focused retrieval draws from named repositories/publishers: PubMed, arXiv, Google Scholar, Semantic Scholar, and major journal publishers (unnamed individually in sources consulted). ([pageon.ai](https://www.pageon.ai/blog/perplexity-academic-mode-sources-only-peer-reviewed-papers))

**Observed fact:** Comet Plus represents a formal content-licensing integration layer with named news publishers (CNN, Washington Post, Condé Nast's full magazine portfolio including The New Yorker/Wired/Vogue/GQ etc., Fortune, Le Figaro, Le Monde, LA Times) — a direct, compensated data-supply relationship rather than open-web scraping for that content set. ([axios.com](https://www.axios.com/2025/08/26/perplexity-comet-plus-subscription), [pressgazette.co.uk](https://pressgazette.co.uk/news/perplexity-launches-ai-subscription-revenue-share-scheme-for-publishers/))

**Observed fact:** A merchant/commerce integration layer exists (§5.10) with unnamed "select merchants," plus a self-serve Merchant Program with free API access for retailers to build custom search/checkout experiences.

**Observed fact:** Consumer product and developer API (Sonar) are separate integration surfaces — no evidence found of a plugin/connector ecosystem analogous to "GPTs" or third-party app marketplaces in the sources consulted.

---

## 9. Artifacts & Outputs

**Observed fact — output types confirmed across sources:**
- Cited text answers (core mode)
- Structured multi-section **research reports** (Deep Research), exportable to PDF/document or convertible to a Page
- **Reports, spreadsheets, dashboards, and simple web apps/mini-apps** (Labs)
- **Publishable articles** with headers, citations, images, and public sharing (Pages) — though one 2026-dated source claims current Pages are **not exportable** out of Perplexity's own surface (§5.6), which would make Pages a walled-garden output format unlike Deep Research's PDF export
- **AI-generated images** (Pro tier feature, per pricing breakdown in §10)
- **AI-generated video**, including a stated cap of "3 video generations/month" on Pro and "15 high-quality videos with audio/month" on Enterprise Max in one source ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) — single-source, flagged for verification
- Mini web apps generated via Labs (functional, not just static reports) — per the Labs launch coverage, these can be genuinely interactive applications, not just documents. ([dev.to](https://dev.to/socialsavvy30/perplexity-labs-launches-ai-tool-for-dashboards-reports-apps-25jb))

**Reasonable inference:** The breadth of output formats (text → report → app → publishable article → image/video) suggests Perplexity is deliberately positioning itself as a general-purpose "output engine" rather than a narrowly scoped research/citation tool — each output format targets a different downstream use case (share on social, present to a boss, build an internal tool, publish for an audience).

---

## 10. Pricing & Plans

**Important caveat before the table:** Because direct WebFetch access to Perplexity's own pricing page was blocked (403), the figures below are compiled from **multiple independent secondary/tracker sites**, which disagreed with each other on several specific numbers (especially rate limits). Where sources agree, confidence is higher; where they diverge, both figures are shown and flagged. **Prices themselves were consistent across sources; usage limits were not.** Treat exact limit numbers as approximate/unverified and confirm against Perplexity's own current pricing page before using them as a competitive benchmark for Eulen's own limit-setting.

| Tier | Price | Included / Gated (per sources; conflicts flagged) |
|---|---|---|
| **Free / Standard** | $0 | Basic Q&A with citations; auto "Best" model routing only (no manual model choice). Pro Search queries: one source says ~5/day, another says ~3/day — **conflicting**. Deep Research: one source says 1/month, another says 5/day — **strongly conflicting, unresolved**. No advanced models, no image/video generation, no Comet browser agent (per one source). |
| **Perplexity Pro** | $20/month or $200/year (~$16.67/mo effective) | Manual model selection (GPT-5.x, Claude Opus/Sonnet, Gemini, Grok, Sonar). Deep Research: one source says 20/day, another implies much higher (500/day per a different review) — **conflicting, unresolved**. Labs: ~50/month (one source). File uploads: ~50 files, 50MB max (one source). Collaboration: ~5 users (one source). AI image generation included. Video generation: ~3/month (one source). ~$5/month in API credits (one source). |
| **Perplexity Max** | $200/month or $2,000/year | Unlimited Labs and Research queries (per one source). Priority/frontier model access (o3-pro, Claude Opus tier). Comet browser included. One source's "Perplexity Computer... orchestrates 19 different AI models" claim is unverified/single-source. |
| **Education Pro** | $10/month (verified students/educators via SheerID-style verification) | "All Pro features" per one source. New tier as of 2026 per both sources consulted. |
| **Enterprise Pro** | $40/seat/month or $400/seat/year | SSO + SCIM provisioning, unlimited team collaboration, audit logging (50+ seats, per one source). Research queries: 500/day (one source) vs. "50/month" (another source) — **strongly conflicting, unresolved**. File uploads: ~15,000 total (one source). SOC 2 Type II; no data used for model training (one source). |
| **Enterprise Max** | $325/seat/month or $3,250/seat/year (one source describes this tier as "custom pricing" instead — **conflicting on whether it's list-priced or custom**) | Unlimited queries across the board (one source). Enhanced file limits (5,000/Space, 10,000/user). Frontier model priority access. Video generation: 15/month with audio (one source). |
| **Comet Plus** (add-on/standalone) | $5/month standalone; included free with Pro and Max | Access to licensed premium journalism from partnered publishers (CNN, Washington Post, Condé Nast titles, Fortune, Le Figaro, Le Monde, LA Times, others). This figure and structure was corroborated across three independent tech-press sources (Axios, Press Gazette, INMA), making it the **most reliably confirmed pricing data point** in this table. |

**Observed fact — API/developer pricing (separate from the consumer plans above, single source, not cross-verified):** Search API cited at $5 per 1,000 requests flat; Sonar API cited at a range from $1/million tokens (base tier) up to $3 input/$15 output per million tokens (Pro tier), with a separate per-request pricing band of $5–$14 per 1,000 requests depending on context size; an "Agentic Research API" is billed at underlying provider rates plus a stated $0.005 per web-search tool invocation. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) — single source, flagged.

---

## 11. Free vs Paid Limitations

**Observed fact (consistent across sources despite disagreeing on exact numbers):** The free tier is capped on the two highest-cost operations — Pro Search-style multi-step queries and Deep Research — with a low daily/monthly ceiling, while basic single-turn Q&A is effectively unlimited. This is the core lever: cheap operations are unmetered, expensive/compute-intensive operations are metered.

**Observed fact:** Free tier lacks manual model selection (auto-routed only), lacks (per at least one source) file upload and image/video generation, and lacks Comet browser agent access. Paid tiers progressively unlock: manual model choice → higher Deep Research/Labs caps → file upload capacity → collaboration seats → image/video generation → browser agent → enterprise admin/compliance controls.

**Observed fact:** Free-tier service is explicitly described as "throttled during peak traffic" by one source, i.e., there is a described QoS/priority degradation for free users beyond simple feature/count gating. ([finout.io](https://www.finout.io/blog/perplexity-pricing-in-2026)) — single source.

**Reasonable inference:** The free tier appears deliberately structured as "generous enough for casual single-question lookups, clearly insufficient for sustained research work" — consistent with a classic freemium wedge where the paid tier is required the moment a user's actual use case is "I am researching a topic," not "I have one question."

---

## 12. Conversion / Purchase Strategy

**Observed fact:** Perplexity runs an open **referral program** for Pro subscribers — a unique link that grants both referrer and referee one free month of Pro on signup, capped at 12 successful redemptions per link. Historical promotional variants ("Give a month, Get a month" and a Comet-specific referral program) have run and since ended (per dates in October/November 2025), indicating referral campaigns are run as time-boxed pushes rather than a single permanent static program. ([perplexity.ai/help-center — Partner Promotions and Referral Programs](https://www.perplexity.ai/help-center/en/articles/11385821-partner-promotions-and-referral-programs))

**Observed fact:** A **student-specific referral program** exists with a notably higher ceiling — up to 24 months of free Pro, earned one free month per successfully SheerID-verified student referral. This is a materially more generous referral mechanic than the general program, reinforcing the deliberate student-acquisition emphasis noted in §2. ([felloai.com](https://felloai.com/how-to-claim-perplexity-pro-for-free-or-cheap/), [demandsage.com](https://www.demandsage.com/perplexity-pro-trial/))

**Observed fact:** Trial mechanics involve card-required promotional trials in at least some campaigns — users who don't add a payment method within 7 days of a trial-notification prompt are downgraded to free; trials auto-renew into a paid subscription unless canceled before the trial ends. There is **no confirmed universal, always-on public 30-day free trial** as of the most recent source consulted (dated August 2026) — some sources reference banner-based trial offers targeted at new/inactive signups rather than a standing offer. ([demandsage.com](https://www.demandsage.com/perplexity-pro-trial/))

**Observed fact:** Comet Plus is bundled at no incremental cost into Pro/Max (§10) — a value-stacking tactic that makes the $20/mo Pro tier look like it now includes a "$5/mo publisher-content subscription" for free, likely intended to raise perceived Pro value without raising Pro's price.

**Reasonable inference:** The overall conversion architecture layers three distinct upgrade motivators: (1) hard usage caps on the highest-value features (Deep Research/Labs) that a serious researcher will hit quickly, (2) segment-specific discounted entry points (Education Pro at half of standard Pro price) to convert price-sensitive but high-engagement users like students, and (3) social/referral loops with materially better terms for students specifically — all pointing at the same underlying strategy of acquiring students cheaply and converting them via usage-limit friction once they're dependent on the product for real research work.

---

## 13. What's Effective

- **Citation-as-trust-UX is a genuinely strong, consistently praised pattern.** The hover-preview-then-click-through citation design, plus a dedicated "Reviewed sources" tab, makes source verification a first-class, low-friction action rather than something the user has to go hunting for. (§3, §6)
- **Terminology built from familiar metaphors** (Thread, Library, Space, Page) lowers the learning curve for non-technical users — a deliberate design choice worth emulating for Eulen's non-technical, first-generation-AI-user student audience.
- **Tiered output formats matched to user intent** (quick answer → structured report → mini-app → publishable article) let a single underlying research capability serve very different downstream needs without forcing the user to leave the product or manually reformat output.
- **The student-first go-to-market motion (Campus Strategists + preferential student referral terms + a discrete Education Pro price point)** is a coherent, multi-pronged strategy rather than a single discount — messaging, community, and pricing all point the same direction. This is directly relevant to Eulen's identical target demographic.
- **Bundling Comet Plus into existing tiers** is an effective perceived-value lever — it raises the ceiling of what "Pro" includes without raising Pro's sticker price, and simultaneously de-risks a legal/reputational liability (publisher lawsuits) by converting it into a licensing partnership.
- **Granular negative-feedback taxonomy** ("Wrong sources" separated from "Inaccurate") shows product-level seriousness about diagnosing citation failures specifically, not just generic answer quality — a good pattern for any citation-heavy product to copy.

---

## 14. What's Weak, Confusing, or Overcomplicated

- **Feature sprawl and naming overlap risk confusing users about which mode to use when.** Deep Research vs. Labs vs. Pro Search vs. Focus modes are, per third-party explainer confusion (§5.2, where even a guide site conflated Focus modes with separate top-level features like "Pro Search" and "Labs"), not cleanly delineated to end users. If professional explainer sites mix these up, average users likely do too.
- **Citation reliability, while comparatively strong, is not solved** — a documented 37% citation-error rate in one comparative review (best-in-class relative to competitors, but still meaning more than 1 in 3 citations checked had some issue) and documented cases of citations subtly misrepresenting their source content. Citations lower user scrutiny ("citations lower your guard") — a design risk where the trust signal outpaces actual reliability.
- **Structural retrieval ceiling on paywalled academic content** (§7) undermines Perplexity's own Academic-focus positioning for serious scholarly work — a student or academic doing real literature review will hit "this key paper isn't accessible" regularly, precisely in the use case Perplexity markets itself toward.
- **Inconsistent/opaque usage limits.** The degree of disagreement found across multiple independent, currently-dated (2026) pricing-tracker sites on Deep Research and Research-query caps (ranging from "5/day" to "500/day" for ostensibly the same or adjacent tiers) suggests Perplexity's own limits either change frequently without clear public documentation, or are inconsistently communicated even to sites whose job is tracking this — a transparency weakness worth avoiding in Eulen's own limit design (§4.6 of Eulen's concept explicitly flags usage-limit values as still open; this is a cautionary data point that ambiguous/frequently-changing limits actively confuse the market).
- **No Arabic-localized interface, despite broad language *output* support.** Perplexity can answer fluently in Arabic (and reportedly ~28 languages total) but the interface chrome itself remains English-only, and users are advised to manually set a preferred response language rather than trust auto-detection. For a product targeting the Jordanian/Levantine market specifically, this is a real, concrete gap. (§15 develops this further as a direct Eulen opportunity.)
- **Pages' apparent lack of export** (single-source claim, §5.6/§9) would be a notable weakness if confirmed — locking a user's own research/writing output inside Perplexity's publishing surface cuts against the "you own your work" expectation researchers and academics generally have.
- **Litigation exposure from publisher lawsuits** (§1) is an ongoing reputational/legal risk baked directly into the core "answer engine scrapes the web" model — not a UX flaw, but a structural business-model risk worth being aware of if Eulen's Elicit/web-search/Firecrawl-based retrieval model could face analogous exposure at scale.

---

## 15. Ideas Relevant to Eulen

1. **Citation UX — hover-preview + dedicated sources tab.** Eulen's RAG/citation surfacing (from Elicit-triggered turns and general knowledge retrieval) should adopt the pattern of inline numbered markers with a hover/tap preview card (source title, snippet, link) plus a separate "sources reviewed" view, rather than dumping a raw source list at the end of an answer. This directly informs the **RAG/citation UX design question** flagged in Eulen's architecture — cheap to implement, high perceived-trust payoff, and Perplexity's version is widely praised.

2. **Separate "wrong source" from "wrong answer" in feedback collection.** When Eulen builds any answer-quality feedback mechanism (thumbs up/down, correction flow), split citation-attribution failures from general inaccuracy in the taxonomy from day one, the way Perplexity does. This gives cleaner signal for later tuning of the retrieval/citation pipeline versus the generation pipeline separately — directly useful given Eulen's RAG layer is architecturally distinct from its reasoning layer.

3. **Model-choice vs. reasoning-effort are two different UX levers — keep them visibly separate.** Perplexity exposes model *choice* (which underlying LLM) as its main power-user lever, with no separate "reasoning effort" dial found in this research. Eulen's concept already mandates that Reasoning Temperature (Low/Medium/High) be **architecturally decoupled** from tool availability. Perplexity's UI offers a useful negative example to react against: because Perplexity conflates "pick a smarter model" with "get better reasoning," a user who wants deeper reasoning has to understand model brand names (GPT-5 Thinking vs. Gemini Flash) rather than turning a simple dial. Eulen's single-model-plus-reasoning-toggle design is simpler for a non-technical student audience precisely because it avoids this model-name literacy requirement — worth stating explicitly as a deliberate differentiator in Eulen's onboarding copy/tooltips.

4. **Conditional tool invocation, made visible.** Perplexity's Deep Research and Labs are explicitly separate "modes" the user must choose to enter (not automatic), whereas Eulen's Elicit invocation is meant to be routed automatically by a classifier on a per-turn basis, invisible to the user as a manual mode-switch. Perplexity's model shows the UX cost of *not* automating this: third-party explainer sites themselves conflate Deep Research/Labs/Pro Search/Focus modes (§14), evidence that manual mode-selection creates real user confusion at Perplexity's feature-count. This is a point of validation, not just risk, for Eulen's automatic/conditional Elicit-routing design — it should reduce an entire category of user confusion Perplexity visibly suffers from, as long as Eulen is careful to still surface *when* Elicit was used after the fact (e.g., a small "used research tool" indicator) so users aren't confused about why some answers take longer or look different.

5. **Memory: persist across model/mode switches, scope it visibly, and give granular controls.** Perplexity's memory design — persisting across model switches, offering separate toggles for "reference past searches" vs. "save session details," and supporting an incognito mode that disables both — is a solid reference pattern for Eulen's own memory layer (an explicitly [OPEN] persistence-mechanism question in Eulen's concept, §4.4). Regardless of which persistence mechanism Eulen's founders choose, Perplexity's *control surface* (view/delete individual memories, toggle by category, disable entirely per-session) is a good UX baseline to replicate, independent of the underlying storage decision.

6. **Per-project memory scoping (Spaces) is a validated pattern for Eulen's per-university/major RAG silos.** Perplexity's Spaces now retain memory scoped to that specific project, layered on top of global user memory. This maps closely onto Eulen's own three-tier RAG design (per-university silo → per-major silo → global index). Consider explicitly whether Eulen's memory layer should have a similar per-silo scoping (e.g., a "this conversation is in your Biology 301 context" memory scope vs. general account memory), rather than one undifferentiated memory pool — directly relevant to the still-[OPEN] memory-layer persistence mechanism question.

7. **Arabic-interface gap is a concrete, evidenced differentiation opportunity.** Perplexity can *answer* in Arabic but its interface chrome stays English-only, and it explicitly recommends users manually set a language preference rather than trust auto-detect (§5, §14). Eulen's concept already commits to full RTL UI support at MVP (not just Arabic chat) — this research directly confirms that a leading, well-funded competitor has *not* closed this gap even for a widely-spoken language, meaning Eulen's RTL/Arabic-interface commitment is a genuine, currently-unmet differentiator in this competitive set, not merely a "nice to have" catching up to incumbents. Worth citing as market validation when the founders revisit localization priorities.

8. **Student-first go-to-market bundle (ambassador program + preferential referral terms + discrete lower price point) is a coherent, replicable playbook**, directly applicable given Eulen targets the same demographic. Specifically: (a) a campus-ambassador program mirrors well onto Jordanian/Levantine university outreach; (b) a materially more generous student referral cap (Perplexity's 24-month student cap vs. general users) is a cheap, high-leverage acquisition lever Eulen could adopt once its own credit-economics are modeled (currently [OPEN] per §4.6 of Eulen's concept); (c) a discrete lower-priced "Education" tier, distinct from the general free tier, is a proven wedge — though Eulen's own tiering (Idle/Mach/Escape) is [DECIDED] and this should only be raised as an option for the founders to consider, not something to silently fold into the existing tier design.

9. **Free-tier throttling during peak load, rather than hard failure, is consistent with Eulen's own "queue, never hard-fail" design principle** (§4.7 of Eulen's concept). Perplexity's reported peak-time throttling of free users is a real-world precedent for graceful service-quality degradation under load rather than outright request rejection — useful precedent to cite if the founders want an example of a comparable product handling saturation without hard failures.

10. **Beware over-fragmenting research/output modes.** Perplexity's proliferation of overlapping surfaces (Deep Research, Labs, Focus: Academic, Pro Search) demonstrably confuses even professional reviewers (§14). If Eulen ever considers adding distinct "modes" beyond its core reasoning-temperature toggle and conditional Elicit routing, this research is a concrete cautionary example: more named modes does not necessarily mean more clarity, and can directly undermine the simplicity Eulen's architecture is designed to preserve (single model + isolated reasoning dial + automatic tool routing).

11. **Paywalled-content retrieval ceiling is directly relevant to Eulen's Elicit/RAG design.** Perplexity's Academic focus mode cannot retrieve paywalled papers with no open-access mirror — a hard structural limitation for any product targeting serious academic research. Given Eulen's RAG layer and Elicit integration will face the identical open-access-only constraint (Elicit itself is subject to the same paywall limits as a third-party research tool), this is worth flagging to the founders as an expectation-setting issue for Eulen's own "what can this actually find for me" onboarding/help copy — students should understand up front that paywalled institutional-database content Elicit/RAG can't reach is a known category of retrieval failure, not a bug, mirroring how Perplexity's own help content handles this expectation.

---

## 16. Sources

- https://www.finout.io/blog/perplexity-pricing-in-2026
- https://www.eesel.ai/blog/perplexity-pricing
- https://coworker.ai/blog/perplexity-enterprise-pricing (surfaced via search, not independently fetched)
- https://www.glbgpt.com/hub/perplexity-price-in-2025/ (surfaced via search, not independently fetched)
- https://felloai.com/perplexity-pricing/ (surfaced via search, not independently fetched)
- https://suprmind.ai/hub/perplexity/pricing/ (surfaced via search, not independently fetched)
- https://perplexityaimagazine.com/perplexity-hub/perplexity-ai-pricing-2026/ (surfaced via search, not independently fetched)
- https://techjacksolutions.com/ai-tools/perplexity/perplexity-pricing/ (surfaced via search, not independently fetched)
- https://costbench.com/software/ai-chatbots/perplexity/ (surfaced via search, not independently fetched)
- https://www.perplexity.ai/hub/blog/introducing-perplexity-deep-research (fetched via jina.ai proxy)
- https://www.geeksforgeeks.org/websites-apps/deep-research-in-perplexity/
- https://mojoauth.com/blog/perplexity-ais-deep-research-tool-how-to-access-and-use-it-for-free (surfaced via search)
- https://www.datastudios.org/post/perplexity-ai-deep-research-how-it-works-limitations-and-use-cases-for-professionals
- https://www.usaii.org/ai-insights/what-is-perplexity-deep-research-a-detailed-overview (surfaced via search)
- https://www.secondtalent.com/resources/perplexity-deep-research-review/ (surfaced via search)
- https://alternativeto.net/news/2025/2/perplexity-introduces-deep-research-for-ai-driven-research-automation
- https://airespo.com/resources/perplexity-spaces-explained-in-depth/
- https://answers.businesslibrary.uflib.ufl.edu/genai/faq/427782 (surfaced via search)
- https://neuraplus-ai.github.io/blog/perplexity-ai-features-benefits-2026.html (surfaced via search)
- https://www.perplexity.ai/hub/blog (surfaced via search, not independently fetched — 403 on direct access)
- https://releasebot.io/updates/perplexity-ai (surfaced via search)
- https://tech.yahoo.com/computing/articles/perplexity-two-features-beyond-just-184707766.html (surfaced via search)
- https://community.perplexity.ai/categories (surfaced via search)
- https://seraphicsecurity.com/learn/ai-browser/perplexity-comet-browser-key-features-reviews-and-security-tips/
- https://www.humansecurity.com/ai-agent/perplexity-comet/ (surfaced via search)
- https://www.usaii.org/ai-insights/perplexity-comet-in-action-real-examples-of-ai-browser-assistance
- https://play.google.com/store/apps/details?id=ai.perplexity.comet&hl=en (surfaced via search)
- https://ucstrategies.com/news/perplexity-comet-ai-browser-what-it-is-how-it-works-and-why-it-changes-search-forever/ (surfaced via search)
- https://techtalksnetwork.com/blog/let-perplexity-comet-browse-for-you (surfaced via search)
- https://www.perplexity.ai/comet (surfaced via search, not independently fetched)
- https://alternativeto.net/news/2025/11/perplexity-brings-its-agentic-web-browser-comet-to-android-with-voice-and-other-ai-features
- https://community.deeplearning.ai/t/perplexity-s-labs-lets-users-create-reports-apps-and-dashboards/826312
- https://dev.to/socialsavvy30/perplexity-labs-launches-ai-tool-for-dashboards-reports-apps-25jb
- https://www.island.io/new-tab/perplexity-launches-labs-ai-project-assistant (surfaced via search)
- https://gigazine.net/gsc_news/en/20250530-perplexity-labs/ (surfaced via search)
- https://analyticsindiamag.com/ai-news-updates/new-perplexity-labs-feature-turns-prompts-into-reports-apps-and-more/ (surfaced via search)
- https://mlq.ai/news/perplexity-labs-launches-ai-powered-workspace-to-transform-ideas-into-apps-and-reports/
- https://www.perplexity.ai/hub/blog/introducing-perplexity-labs (surfaced via search, not independently fetched)
- https://tech.yahoo.com/articles/perplexity-launches-labs-help-turn-150343875.html (surfaced via search)
- https://tech.yahoo.com/computing/articles/one-hottest-ai-apps-just-200225742.html (surfaced via search)
- https://dev.to/dr_hernani_costa/perplexity-labs-for-developers-ai-powered-app-building-4k5i (surfaced via search)
- https://www.glbgpt.com/hub/what-are-the-different-focus-modes-in-perplexity-ai-full-guide-2025/
- https://acodez.in/gen-ai-models-comparison/ (surfaced via search)
- https://www.chatari.com/compare/claude-vs-grok-vs-perplexity/ (surfaced via search)
- https://pros-inc.medium.com/comparison-of-top-ai-models-claude-ai-chatgpt-deepseek-grok-gemini-perplexity-ai-99a1d9caf395 (surfaced via search)
- https://www.firstaimovers.com/p/perplexity-ai-models-2025-guide
- https://www.clickforest.com/en/blog/ai-tools-comparison (surfaced via search)
- https://trackmyvisibility.com/blogs/llm-behavior/claude-vs-perplexity/ (surfaced via search)
- https://agilefever.com/chatgpt-vs-grok-vs-gemini-vs-claude-vs-perplexity/ (surfaced via search)
- https://toolchase.com/blog/how-to-use-perplexity/
- https://www.educatorstechnology.com/2026/02/perplexity-ai-for-research.html (surfaced via search)
- https://aivoraai.github.io/blog/perplexity-ai-for-academic-research.html (surfaced via search)
- https://aiweekly.co/learning-ai/generative-ai/how-to-use-perplexity (surfaced via search)
- https://www.pageon.ai/blog/perplexity-academic-mode-sources-only-peer-reviewed-papers
- https://docs.perplexity.ai/docs/cookbook/articles/academic-search/README (surfaced via search)
- https://perplexityaimagazine.com/perplexity-hub/perplexity-ai-focus-modes-explained/ (surfaced via search)
- https://perplexityaimagazine.com/perplexity-hub/how-to-use-perplexity-ai-for-research/ (surfaced via search)
- https://perplexityaimagazine.com/perplexity-hub/how-to-use-perplexity-for-academic-research/ (surfaced via search)
- https://www.vertechacademy.com/blog/how-to-use-perplexity-ai-research-students-guide (surfaced via search)
- https://sureprompts.com/blog/how-to-use-perplexity
- https://memeburn.com/perplexity-ai-review/ (surfaced via search)
- https://www.datastudios.org/post/does-perplexity-hallucinate-less-than-chatgpt-when-searching-the-web-reliability-and-fact-checking
- https://zplatform.ai/ai-reviews/perplexity-ai/ (surfaced via search)
- https://konabayev.com/blog/perplexity-ai-review/ (surfaced via search)
- https://toolchase.com/blog/perplexity-ai-review/ (surfaced via search)
- https://toolkitbyai.com/perplexity-ai-review/
- https://techsifted.com/reviews/perplexity-ai-review-2026/ (surfaced via search)
- https://www.optimove.com/resources/ai-marketing-tools/perplexity
- https://www.perplexity.ai/hub/blog/perplexity-s-2024-campus-strategist-program (surfaced via search, not independently fetched)
- https://www.perplexity.ai/campus-partners (surfaced via search, not independently fetched)
- https://www.pampermenetwork.com/index.php?option=com_alphauserpoints&view=creatormanager&layout=detailblogfeed&id=5919&lang=en
- https://marcwatkins.substack.com/p/an-open-letter-to-perplexity-ai
- https://job-boards.greenhouse.io/perplexityai/jobs/4674991007 (surfaced via search)
- https://www.uxdesigninstitute.com/blog/perplexity-ai-and-design-process/ (surfaced via search)
- https://www.scribd.com/document/975522051/How-to-Use-Threads-in-Perplexity
- https://medium.com/@tselvaraj/build-a-perplexity-like-user-interface-for-your-private-data-1930bf0f7e72 (surfaced via search)
- https://mttmr.com/2024/01/10/perplexitys-high-bar-for-ux-in-the-age-of-ai/ (surfaced via search)
- https://aiuxplayground.com/teardowns/perplexity/output/
- https://wisechecker.com/disable-auto-suggested-follow-up-questions-perplexity/
- https://designwithai.substack.com/p/ai-is-evolving-fast-is-ux-ready (surfaced via search)
- https://hub-prod.perplexity.ai/hub/blog/getting-started-with-perplexity (attempted fetch, returned 404)
- https://medium.com/design-bootcamp/how-to-effectively-use-perplexity-ai-in-ux-design-2cb89b6b6490 (surfaced via search)
- https://www.perplexity.ai/help-center/en/articles/11132456-how-to-use-the-perplexity-voice-assistant-for-ios (surfaced via search, not independently fetched — 403 on direct access)
- https://www.perplexity.ai/help-center/en/articles/10450852-how-to-use-the-perplexity-android-assistant (surfaced via search, not independently fetched)
- https://www.datastudios.org/post/perplexity-ai-and-voice-conversation-features-live-queries-and-real-time-responses (surfaced via search)
- https://www.firstaimovers.com/p/perplexity-voice-mode
- https://alternativeto.net/news/2025/4/perplexity-launches-ios-voice-assistant-with-multi-app-capabilities/ (surfaced via search)
- https://www.samsung.com/us/support/answer/ANS10010357/ (surfaced via search)
- https://tech.yahoo.com/phones/articles/perplexitys-android-assistant-debuts-live-200055268.html (surfaced via search)
- https://www.techradar.com/computing/artificial-intelligence/perplexitys-voice-assistant-offers-a-siri-alternative-for-iphones (surfaced via search)
- https://www.techradar.com/computing/artificial-intelligence/perplexitys-ai-assistant-goes-mobile-on-android (surfaced via search)
- https://www.perplexity.ai/hub/blog/perplexity-pages (surfaced via search, not independently fetched)
- https://writingmate.ai/blog/how-to-create-and-read-perplexity-pages
- https://www.howtogeek.com/perplexity-ais-pages-lets-you-polish-and-publish-your-queries-but-who-is-it-for/
- https://venturebeat.com/ai/perplexity-goes-beyond-ai-search-launches-publishing-platform-pages
- https://www.generativeaipub.com/p/perplexitys-new-pages-feature-lets (surfaced via search)
- https://gptprompts.ai/perplexity-pages-guide
- https://pmtechhouse.com/p/perplexity-pages-create-edit-share (surfaced via search)
- https://www.qwe.edu.pl/tutorial/perplexity-ai-pages-create-articles/
- https://hub-prod.perplexity.ai/hub/blog/perplexity-pages (surfaced via search)
- https://www.inma.org/blogs/product-initiative/post.cfm/what-perplexity-s-comet-plus-offers-news
- https://ppc.land/perplexity-announces-comet-plus-with-major-news-publishers/ (surfaced via search)
- https://x.com/rohanpaul_ai/status/1960241980468015573 (surfaced via search)
- https://pressgazette.co.uk/news/perplexity-launches-ai-subscription-revenue-share-scheme-for-publishers/
- https://www.perplexity.ai/hub/blog/introducing-comet-plus (surfaced via search, not independently fetched)
- https://www.perplexity.ai/hub/blog/announcing-comet-plus-launch-partners (surfaced via search)
- https://www.editorandpublisher.com/stories/perplexity-launches-ai-subscription-revenue-share-scheme-for-publishers,258121 (surfaced via search)
- https://www.leadgen-economy.com/blog/perplexity-comet-200m-comet-plus-publisher-revenue-share/ (surfaced via search)
- https://www.axios.com/2025/08/26/perplexity-comet-plus-subscription
- https://mediacopilot.substack.com/p/perplexity-comet-plus (surfaced via search)
- https://www.oreateai.com/blog/perplexity-ai-bridging-the-language-gap-with-arabic-support/1dab26820f6281e9592bfce99f204234 (surfaced via search)
- https://autogpt.net/perplexity-ai-language-support-for-urdu-and-arabic-users/ (surfaced via search)
- https://seabuckdigital.com/perplexity-ai-supported-languages/ (surfaced via search)
- https://www.startupeditor.com/perplexity-ai-arabic-language-support-capabilities-features-and-future-of-multilingual-ai-search/
- https://techlearnflow.com/does-perplexity-ai-arabic-language-support-complete-guide-for-2026/
- https://isa.nl.libguides.com/ECIS_MLIE_2024/AI_search (surfaced via search)
- https://www.investing.com/news/company-news/perplexity-launches-ai-assistants-with-memory-capabilities-93CH-4380205 (surfaced via search)
- https://newsletter.h-farm.ai/p/perplexity-introduces-ai-memory-for-personalized-conversations (surfaced via search)
- https://yourstory.com/ai-story/perplexity-memory-ai-assistants (surfaced via search)
- https://blog.intramind-srl.com/en/home/post/perplexity-ai-memory-feature-personalized-contextual-ai-across-models (surfaced via search)
- https://www.perplexity.ai/help-center/en/articles/13654357-memory-for-enterprise-organizations (surfaced via search, not independently fetched)
- https://www.perplexity.ai/hub/blog/introducing-ai-assistants-with-memory (surfaced via search, not independently fetched)
- https://supermemory.ai/blog/how-perplexity-memory-works/
- https://www.perplexity.ai/changelog/what-we-shipped---december-5th (surfaced via search, not independently fetched)
- https://arxiv.org/pdf/2603.23231 (surfaced via search, not independently fetched — unrelated academic paper referencing "PERMA" memory benchmarking, tangential)
- https://www.aydesign.ai/blog/ai-citation-source-ui-patterns-2026 (surfaced via search)
- https://aiuxplayground.com/teardowns/compare/trust-privacy-settings/ (surfaced via search)
- https://7wdata.be/uncategorized/citations-grounding-proof/ (surfaced via search)
- https://aiuxplayground.com/teardowns/perplexity/citations/
- https://www.unusual.ai/blog/perplexity-platform-guide-design-for-citation-forward-answers (surfaced via search)
- https://www.aiuxplayground.com/gallery/perplexity-citations/
- https://blakecrosley.com/guides/design/perplexity (surfaced via search)
- https://www.shapeof.ai/patterns/citations (surfaced via search)
- https://www.demandsage.com/perplexity-pro-trial/
- https://www.perplexity.ai/help-center/en/articles/11385821-partner-promotions-and-referral-programs (surfaced via search, not independently fetched)
- https://www.glbgpt.com/hub/perplexity-free-trial-in-2025/ (surfaced via search)
- https://www.perplexity.ai/help-center/en/articles/10353002-billing-faq-for-pro-plan-subscribers (surfaced via search, not independently fetched)
- https://www.datastudios.org/post/perplexity-ai-free-trials-and-premium-access-what-s-available-and-how-to-unlock-it-in-2025 (surfaced via search)
- https://affinco.com/perplexity-pro-free-trial/ (surfaced via search)
- https://felloai.com/how-to-claim-perplexity-pro-for-free-or-cheap/
- https://thecuberesearch.com/perplexity-buy-with-pro-launches-new-era-ecommerce/
- https://alhena.ai/blog/perplexity-shopping-merchants-setup-guide/ (surfaced via search)
- https://www.innovationleader.com/moves-that-matter/perplexity-ai-powered-shopping/ (surfaced via search)
- https://www.hypotenuse.ai/blog/perplexity-shop-like-a-pro-what-it-is-and-ways-to-gain-visibility
- https://www.perplexity.ai/hub/blog/shop-like-a-pro (surfaced via search, not independently fetched)
- https://www.folio3.ai/ai-pulse/perplexity-launches-ai-shopping-assistant-challenge-google-amazon
- https://stellagent.ai/insights/perplexity-shopping-buy-with-pro (surfaced via search)
- https://aiadvantageagency.com/perplexity-merchant-program/ (surfaced via search)
- https://www.emarketer.com/content/perplexity-ecommerce-buy-with-pro (surfaced via search)
- https://www.practicalecommerce.com/perplexity-shopping-tests-ecommerce-smbs (surfaced via search)

**Note on WebFetch failures:** Direct WebFetch attempts against perplexity.ai's own homepage (`https://www.perplexity.ai/`), pricing page (`https://www.perplexity.ai/pricing`), a hub blog post, and a help-center article all returned HTTP 403 Forbidden. A jina.ai reader-proxy fetch of the homepage returned only a cookie-consent fragment (insufficient content); a proxy fetch of the Deep Research blog post succeeded and is cited above. A direct fetch of `hub-prod.perplexity.ai/hub/blog/getting-started-with-perplexity` returned HTTP 404. These failures are disclosed per the assignment's instruction to state explicitly when something could not be verified rather than fabricate it.
