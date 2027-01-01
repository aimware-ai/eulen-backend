# Eulen plans, prices and the cost ceilings

Founder brief of 2026-11-08, the closure brief of 2026-11-10, and the decisions of 2026-11-11. The
decision record is `EULEN_BACKEND_ARCHITECTURE.md` §32.107, §32.109 and §32.110; the arithmetic is
`eulen/accounts/cost_ceiling.py`; `uv run --frozen python -m tools.cost_ceiling` prints every figure
below from the live configuration and price catalog. Taxes are outside these figures entirely, by
founder decision: revenue here is the price before any tax.

## 1. The plans

| | Idle | Plus | Pro | Max |
|---|---|---|---|---|
| Monthly | Free | **$9** | **$19** | **$39** |
| Annual | n/a | **$89** ($7.42 a month) | **$179** ($14.92 a month) | **$359** ($29.92 a month) |
| General credits, 5h / 5d | see §3 | 124 / 405 | 281 / 914 | 422 / 1,374 |
| Web-search credits, 5h / 5d | see §3 | 14 / 48 | 28 / 97 | 54 / 181 |
| Absorbed-failure budget per 5 days | see §3 | 48 | 48 | 68.7 |
| Deep Research | none | 1 run per 5 days | 2 runs per 5 days | full |
| Council, agent and scheduled tasks, creating study groups | no | no | no | yes |
| Eulen's skills (every one, founder 2026-11-12) | yes | yes | yes | yes |
| Eulen Kit, for a person's own apps and tools (founder, 2027-01-02) | no | yes | yes | yes |
| Queue priority | standard | priority | priority | highest |

The prices are founder decisions and are not derived here. Max's windows are derived from its
price and its 49% ceiling. Plus's and Pro's general windows are 1.40× what their price first sized
at 49%, the measured rise in a turn's mean cost on DeepSeek-V4.1-Flash-1214, and their ceiling is
62% so those windows fit it **[DECIDED — founder, 2026-12-15]**. Their web-search windows, and
every other figure on this page, are unchanged. A credit is $0.001 of cost at DeepSeek's peak rate.

**Pro is the new middle plan.** Today's Pro is Max, unchanged in what it can do. **[DECIDED —
founder, 2026-11-11]** Pro has the same features as Plus, about twice the usage, twice the Deep
Research (2 runs per 5 days against 1), and no Council, which is Max's alone. Its windows are
2.26× Plus's, both grown 1.40× on 2026-12-15 from the 2.27× the 49% ceiling first sized: the
founder kept them rather than make them exactly double. The entitlement table (`eulen/accounts/entitlements.py`) is the one place to change it.

### The annual discount schedule

Each annual price against twelve monthly payments, cumulative up the ladder:

| Plan | 12 monthly | Annual | Saved | Discount | Step from the plan below |
|---|---|---|---|---|---|
| Plus | $108 | $89 | $19 | **17.59%** | base |
| Pro | $228 | $179 | $49 | **21.49%** | +3.90 points |
| Max | $468 | $359 | $109 | **23.29%** | +1.80 points |

The discount rises at each step, as the brief asks. **One thing the fixed prices do not do:** the
steps are not equal, 3.90 points and then 1.80. Equal steps from Plus to Max would be 2.85 points
each, which would put Pro at about $181.40 a year. The prices were left as given.

`eulen.accounts.subscriptions.annual_discount` computes these from the configured prices, so the
schedule cannot drift from them.

Because annual is each plan's lowest revenue, **the windows are sized for it**. A monthly payer leaves
more margin rather than getting a larger allowance. A plan whose Stripe price differs from the
configured price is withheld and logged, because its ceiling would have been computed from a price
nobody is charging: it is left off the pricing view, refused at checkout and never charged as a
seat fallback (`StripeGateway.sellable_price`, architecture §32.111).

## 2. The ceiling

Over any 31 days, one paying student costs at most their plan's ceiling of the lowest monthly
revenue of their plan: **62% for Plus and Pro, 49% for Max** (founder, 2026-11-08; Plus and Pro
raised 2026-12-15). Each plan has its own setting (`cost_ceiling_fraction_plus`, `_pro`, `_max`),
so one plan's ceiling moves nothing for another. Worst case, with windows full on day one, at
DeepSeek's peak price:

| USD per 31 days | Plus | Pro | Max |
|---|---|---|---|
| Lowest monthly revenue (annual price / 12) | 7.4167 | 14.9167 | 29.9167 |
| **Ceiling (62% / 62% / 49%)** | **4.5983** | **9.2483** | **14.6592** |
| Card processing (4.4% + $0.30 on the annual charge, over 12) | 0.3513 | 0.6813 | 1.3413 |
| Shared-cost contribution, 5% of revenue | 0.3708 | 0.7458 | 1.4958 |
| Weekly recaps, 5 at their hard bound | 0.1260 | 0.1260 | 0.1260 |
| Left for the student's usage | 3.7502 | 7.6952 | 11.6960 |
| Windows fully emptied: 7.2 × (general + web search + absorbed) | 3.6072 | 7.6248 | 11.6906 |
| **Total worst case** | **4.4554** | **9.1780** | **14.6538** |
| **Share of revenue** | **60.07%** | **61.53%** | **48.98%** |

### Why the windows are not the guarantee

A failed call is free to the student, so it never touches a window, and every action is charged once
it has finished, which can take a window below zero (architecture §32.155). The guarantee is a check made before every billed call leaves, under
the student's admission lock, written in one transaction with the check:

> real cost over the trailing 31 days, charged and absorbed alike
> + what everything unfinished is committed to
> + this call's worst case
> must fit what the ceiling leaves for usage, or the call is not made.

| Circumstance | How it is covered |
|---|---|
| 31-day month, windows full on day one | 7.2 windows in the sizing; a rolling 31 days in the gate |
| Concurrent requests | The admission lock, and every call in flight counted at its worst case |
| Failures | Absorbed lines are counted as real cost |
| Peak pricing | The catalog is at peak; off-peak only lowers real cost |
| Abandoned or lost calls | Kept on the record at their bound, then counted |
| Embeddings, reranks, searches, page reads | Each clears the same gate before it leaves |

**The price of the guarantee.** Near the very end of a maxed-out 31 days, a call can be refused because
its worst case no longer fits, even though the windows have room. Only a student emptying every window
from day one reaches this. Purchased credits still work, and the refusal says when it lifts.

**What the ceiling does not cover.** A chargeback is a reversal of revenue, not consumption. One-time
and collectively shared investment is outside by founder decision: book-library OCR, corpus embeddings,
general evaluation. Purchased overage credits are outside because the student pays for them, at 1.4×
cost.

### Citation corrections and the absorbed budget

A citation correction is Eulen's own error, so Eulen pays for it, from a budget of 5% of the plan's
5-day window, and never less than 48 credits. Five percent of Plus's window would be about 14 credits,
less than one correction at the default level is predicted to cost, so every correction would have
been refused. 48 credits is one correction at the most expensive level, or about three at the default
one. The floor counts inside the windows' sizing, so it is paid for inside the ceiling. When the
budget is spent, a correction is skipped and the student gets the honest uncited answer (§10.12).

## 3. Idle

Idle earns nothing, so 49% of its revenue would be nothing. **[DECIDED — founder, 2026-11-11]** Each
account has **one free session**: one chat turn, with the files attached to it and the searches its
answer makes, then the paywall. It replaces the one-time allowance of 1M input or 1M output tokens.

- The session is used when a turn is answered, or stopped once its work has begun. A turn that failed
  on Eulen's or the provider's side leaves it unused.
- A second turn cannot start while the first is running.
- After the session, every action that costs anything meets the paywall. Drafting, flashcard
  generation and embedding a fact the student wrote are not part of it at all.
- Everything the session costs, files, searches and failed calls included, is held under one cap:
  what 500,000 input and 500,000 output tokens cost at DeepSeek's peak rate, **$0.75**. It is the same
  per-call gate as every paid plan's ceiling, over the whole life of the account.

## 4. Allocation method

| Cost | Method | Where |
|---|---|---|
| The student's own usage: AI, embeddings, rerank, OCR, transcription, web search, page fetching, memory | Charged exactly at catalogued cost | Credits |
| OpenRouter's 5.5% credit-purchase fee | Inside every gateway model's catalogued rate (× 1.055) | `catalog.toml` |
| Card processing | Exact formula per plan and interval | Deducted from the cap |
| Weekly recaps | Hard bound × 5 | Deducted from the cap |
| Firecrawl, hosted browser, Tinybird, Railway, Postgres, Redis, storage, email, error tracking | **5% of revenue** | Deducted from the cap |
| Book-library OCR, corpus embeddings, general evaluation | None: Eulen's investment | Outside |

A fixed share of revenue holds the ceiling at any headcount, where a shared bill per student would
depend on how many students pay. It is a contribution: Eulen absorbs whatever the 5% does not cover.
`tools.cost_ceiling --plus N --pro N --max N --shared-bill X` reports the share of the bill recovered,
and the fraction should be lowered before it reaches 100%.

## 5. Consequences to weigh

- **Windows are small at these prices.** A default-level message typically costs about 9 credits, so
  Plus allows about 9 such messages per 5 hours and about 31 per 5 days. Lower levels go further.
- **Plans are not exactly proportional to price.** Plus, Pro and Max windows are about 1 : 2.3 : 4.8
  against annual prices of 1 : 2.0 : 4.0. The processor's fixed fee, the recap bound and the absorbed
  floor are the same dollar amounts on every plan, so they weigh most on the cheapest.
- **Institutional seats** are limited to about 9% to 12% off (Plus 11.7%, Pro 8.8%, Max 10.2%),
  because a seat keeps its plan's windows whatever it sold for. A deeper discount is refused at
  provisioning.
