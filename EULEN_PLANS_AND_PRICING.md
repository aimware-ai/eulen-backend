# Eulen plans, prices and the 49% cost ceiling

Founder brief of 2026-11-08. The decision record is `EULEN_BACKEND_ARCHITECTURE.md` §32.107; the
arithmetic is `eulen/accounts/cost_ceiling.py`; `uv run --frozen python -m tools.cost_ceiling`
prints every figure below from the live configuration and price catalog. Each statement is marked
**[verified]** (read from this repository or computed by it), **[reported]** (a published or
secondary source, linked at the end) or **[assumption]** (a judgment, stated as one).

## 1. The plans

| | Idle | Plus | Pro |
|---|---|---|---|
| Monthly | Free | **$20** | **$60** |
| Annual | n/a | **$200** ($16.67 a month) | **$600** ($50 a month) |
| General credits, 5h / 5d | see below | 225 / 734 | 710 / 2,308 |
| Web-search credits, 5h / 5d | see below | 37 / 124 | 93 / 305 |
| Absorbed-failure budget per 5 days | n/a | 36.7 | 115.4 |
| Default-level messages, 5h / 5d (estimate) | about 145 in total | about 26 / 86 | about 83 / 271 |

**Idle** is a one-time allowance per account: 1,000,000 input tokens or 1,000,000 output tokens,
whichever is reached first, then the paywall. Its rolling windows still exist in configuration
because every action holds against one, but they are set where they can never be the limit.

### How Pro's price was reached

The brief required a price above $30, proportional to Plus at $20, from research.

- **Proportionality.** Mach and Escape were priced 1:3. Holding that against Plus at $20 gives **$60**.
- **International consumer AI.** A roughly $20 standard tier is universal (ChatGPT Plus, Claude Pro,
  Google AI Pro, Perplexity Pro), and the next tier is about $100 (ChatGPT Pro, Claude Max) to
  $200 **[reported: 1, 2]**. $60 sits below the international next step.
- **Direct competitors, academic research tools.** Reported Pro-level prices are about $40 (Scite)
  and $75 (Elicit) **[reported: 3]**, against entry prices of $10 to $20. $60 sits between them,
  and its 3× ratio is the low end of what those vendors charge (about 3.3× to 3.9×).
- **Affordability.** The table below is why I did not go higher.

| | Minimum wage, monthly | Plus $20 | Pro $60 | GDP per head, PPP (2024) |
|---|---|---|---|---|
| Jordan | JOD 290, about $409 **[reported: 4]** | 4.9% | 14.7% | about $13,400 **[reported: 7]** |
| Iraq | IQD 350,000, about $240 to $267 **[reported: 5]** | 7.5% to 8.3% | 22% to 25% | about $12,000 to $13,000 **[reported: 7]** |
| West Bank | NIS 1,880, about $510 **[assumption on the exchange rate; wage reported: 6]** | about 3.9% | about 11.8% | about $4,400 for West Bank and Gaza **[reported: 8]** |

**What I could not find.** No study of what students in Jordan, Palestine or Iraq will pay for an
AI subscription, and no national figure for student allowances. The evidence is income-based and
indirect. At these incomes $60 is a price for a small group of heavy users and for institutions,
and Plus at $20 is itself steep. **Regional pricing is the obvious lever**, reportedly used by
ChatGPT Go at about $5 in Jordan and Iraq **[reported: 9]**, but a lower price lowers the ceiling
and the windows with it, so it would need its own sizing.

### Annual billing

Two months free (16.7% off): Plus $200, Pro $600. That is what Claude Pro and Perplexity Pro charge
at the $20 tier **[reported: 1]**, and it falls in the 15% to 20% range usually cited for annual
discounts **[reported: 10]**. Annual is already the default toggle, and Stripe annual price ids
already exist (`STRIPE_PRICE_PLUS_YEAR`, `STRIPE_PRICE_PRO_YEAR`).

Because annual is the plan's lowest revenue, **the windows are sized for it**, so a monthly payer
has more margin rather than a larger allowance: one set of windows, and the ceiling holds on both.

A plan whose Stripe price differs from the configured price is withheld and logged, because its
ceiling would have been computed from a price nobody is charging.

## 2. The ceiling

Over any 31 days, one paying student costs at most 49% of the lowest monthly revenue of their
plan. Worst case, with windows full on day one, at DeepSeek's peak price **[verified]**:

| USD per 31 days | Plus | Pro |
|---|---|---|
| Lowest monthly revenue (annual price / 12) | 16.6667 | 50.0000 |
| **49% ceiling** | **8.1667** | **24.5000** |
| Card processing (4.4% + $0.30 on the annual charge, over 12) | 0.7583 | 2.2250 |
| Shared-cost contribution, 5% of revenue | 0.8333 | 2.5000 |
| Weekly recaps, 5 at their hard bound | 0.1260 | 0.1260 |
| Left for the student's usage | 6.4490 | 19.6490 |
| Windows fully emptied: 7.2 × (general + web search + absorbed) | 6.4418 | 19.6445 |
| **Total worst case** | **8.1595** | **24.4955** |
| **Share of revenue** | **48.96%** | **48.99%** |
| The same on the monthly plan | 43.7% | 42.9% |

### Why the windows are not the guarantee

"Under any circumstances" cannot rest on windows: a failed call is free to the student, so it
never touches one, and a turn that costs more than its hold is debited afterwards. The guarantee
is a gate at admission (`CreditService.reserve`, `top_up`), under the student's admission lock:

> real cost over the trailing 31 days, charged and absorbed alike
> + the worst case of everything still running
> + this action's worst case
> must fit what the ceiling leaves for usage, or the action is refused.

| Circumstance | How it is covered |
|---|---|
| 31-day month, windows full on day one | 7.2 windows in the sizing; a rolling 31 days in the gate |
| Concurrent requests | The admission lock, and every running action counted at its worst case |
| Failures | Absorbed lines are counted as real cost |
| Peak pricing | The catalog is at peak; off-peak only lowers real cost |
| Abandoned streams | Filed at their bound by the existing ledger, then counted |
| Overruns past a hold | Counted in the running worst case before they can occur |

**The price of the guarantee.** Near the very end of a maxed-out 31 days, the gate can refuse a
message because its worst case (about $1.08) no longer fits, even though the windows have room.
Only a student emptying every window from day one reaches this. Purchased credits still work, and
the refusal says when it lifts.

**What the ceiling does not cover.** A chargeback ($15, §Stripe in `OPERATIONS.md`) is a reversal
of revenue, not consumption, so it is outside. So is one-time and collectively shared investment,
by founder decision: book-library OCR, corpus embeddings, general evaluation. Purchased overage
credits are outside because the student pays for them, at 1.4× cost.

## 3. Idle's separate hard cap

Idle earns nothing, so 49% of its revenue would be nothing. Its cap is its allowance:

- Both thresholds stopped just short: 1M input at $0.30 plus 1M output at $1.20 = **$1.50** at peak.
- A web search, an OCR page or a gateway model counts as the input tokens the same money would
  buy, so the bound holds whatever the allowance is spent on. Cached input counts in full.
- One action can start just under a threshold and run past it. The gate therefore also holds
  lifetime cost, including what is running, to the allowance plus one action's worst case: **at
  most about $2.58 once per account**. In practice the overshoot is about one message, under a cent.
- A failure Eulen absorbed still counts against the allowance: it is a bound on cost, and the
  provider billed those tokens.

It is a one-time acquisition cost. The earlier $1.00-a-month budget and the 69 / 225 windows
(§32.104) are superseded.

## 4. Allocation method

| Cost | Method | Where |
|---|---|---|
| The student's own usage: AI, embeddings, rerank, OCR, transcription, web search, page fetching, memory | Charged exactly at catalogued cost | Credits |
| OpenRouter's 5.5% credit-purchase fee **[reported: 11]** | Inside every gateway model's catalogued rate (× 1.055), so each call draws it from the student's credits | `catalog.toml` |
| Card processing **[reported: 12]** | Exact formula per plan and interval | Deducted from the cap |
| Weekly recaps | Hard bound × 5 | Deducted from the cap |
| Firecrawl, hosted browser, Tinybird, Railway, Postgres, Redis, storage, email, error tracking | **5% of revenue** | Deducted from the cap |
| Book-library OCR, corpus embeddings, general evaluation | None: Eulen's investment | Outside |

**Why a percentage, per your instruction.** A shared bill per student depends on how many students
pay. A fixed share of revenue does not, so the ceiling holds at any headcount. It is a
contribution: Eulen absorbs whatever the 5% does not cover.

**Why 5%.** Published hosting benchmarks run from 8% to 35% of revenue by stage **[reported: 13]**.
5% is deliberately below all of them, so students contribute without carrying the bill
**[assumption]**. It is one setting (`SHARED_COST_CONTRIBUTION_FRACTION`).

**The shared monthly bill, first estimate [assumption unless marked]:** Firecrawl Standard about
$83 **[reported: 14]**; hosted browser $0 (dormant, **[verified]**); Railway compute, Postgres,
Redis and identity about $250 at the rates in `OPERATIONS.md`; Resend $20 **[reported: 14]**;
Sentry $0 to $26; storage a few dollars. About **$400 a month, before Tinybird**, whose current
price I could not confirm.

**The rule that students never carry the whole bill** is watched, not automatic. At 300 Plus and 40
Pro annual students the 5% brings in $350, about 88% of that bill; somewhere past that it would
exceed it. `tools.cost_ceiling --plus N --pro N --shared-bill X` reports the recovered share, and
the fraction should be lowered before it reaches 100%. Lowering it only raises what students may use.

## 5. Consequences to weigh

- **Doubling the price does not double the allowance.** Mach at $10 had 660 credits per 5 days; Plus
  at $20 has 734. The difference went to the annual discount, the full-start month (7.2 windows, not
  6.2), the 49% line, card fees and the 5% contribution. Each is something the brief asked for.
- **Plus and Pro are 3.1× apart**, not exactly 3×, because the processor's fixed fee weighs less on
  a larger charge.
- **Institutional seats** are limited to about 10% off (Plus 10.4%, Pro 10.1%), down from a schedule
  reaching 35%, because a seat keeps its plan's windows whatever it sold for. A deeper discount is
  refused at provisioning, and `quote` now takes the tier and reports when the ceiling limited it.
- **Deep Research and Council** still reserve more than Plus's and Pro's 5-hour windows at their
  worst case. That is the open decision on `feat/retire-deepinfra`, and this work does not change it.
- **Token shapes are from an earlier checkpoint** of the served model. The message counts above are
  estimates; the dollar bounds are not, because credits are dollars.

## Sources

1. [Sentisight, AI subscription prices 2026](https://www.sentisight.ai/ai-price-comparison-gemini-chatgpt-claude-grok/), [Izzedo](https://www.izzedo.chat/blog/best-ai-subscription) (secondary; vendors change these often)
2. [AI Pricing Guide 2026](https://aibusinessweekly.net/p/ai-pricing-guide-2026)
3. [Costbench, Elicit vs Scite](https://www.costbench.com/compare/elicit-vs-scite/), [Costbench, Scite](https://costbench.com/software/ai-research-tools/scite) (aggregator; sources conflict)
4. [WageIndicator, Jordan minimum wage](https://wageindicator.org/salary/minimum-wage/minimum-wages-news/2025/minimum-wage-updated-in-jordan-from-01-january-2025-january-15-2025)
5. [Playroll, Iraq](https://www.playroll.com/global-hiring-guides/iraq), [Shafaq News](https://shafaq.com/en/Economy/Iraq-s-567-monthly-wage-trails-living-costs-nearly-threefold)
6. [PCBS labour release](https://www.pcbs.gov.ps/media/q5gbwjif/interworkday2025e.pdf)
7. [IMF WEO datamapper](https://www.imf.org/external/datamapper/PPPPC@WEO/SAU/QAT/KWT/ARE/BHR), [Economy of Jordan](https://en.wikipedia.org/wiki/Economy_of_Jordan)
8. [Trading Economics, World Bank series](https://tradingeconomics.com/west-bank-and-gaza/gdp-per-capita-ppp-current-international-$-wb-data.html)
9. [GetCheapAI, ChatGPT Go by region](https://www.getcheapai.com/subscription/chatgpt-go) (one aggregator, unconfirmed)
10. [Monetizely on annual discounts](https://www.getmonetizely.com/articles/how-to-structure-the-perfect-annual-discount-a-guide-for-saas-leaders) (consultancy)
11. [OpenRouter support](https://openrouter.ai/support), [Amnic](https://amnic.com/blogs/openrouter-pricing)
12. [NerdWallet, Stripe fees](https://www.nerdwallet.com/business/software/learn/stripe-fees) (secondary; a Stripe account outside the US has different rates)
13. [Wring, cloud costs for SaaS](https://wring.co/blog/cloud-costs-for-saas-companies) (vendor blog)
14. [Orb, Firecrawl](https://www.withorb.com/pricing-atlas/firecrawl), [Resend pricing](https://www.resend.com/pricing.md)
