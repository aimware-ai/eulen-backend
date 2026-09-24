# Conversation depth: what is published, and what it does not settle

Eulen has no production traffic, so the depth distribution its credit model depends on
cannot be measured here yet. `tools/ledger.py --report depth` is the instrument that will
answer it (added 2026-09-22); this is what the outside world already knows, gathered so the
interim decision rests on evidence rather than on the 3-turn shape of
`eval/thinking/corpus.json`.

**Every figure below is external.** Nothing in this file is an Eulen measurement, and it is
kept separate from `REPORT.md` for that reason.

---

## 1. In-the-wild assistants

These are the right analogue: a general-purpose assistant a person opens when they choose
to, with no assigned task and no session to complete.

| Source | What it is | Scale | Median | Mean | Tail |
|---|---|---|---|---|---|
| **BurstGPT** ([arXiv 2401.17644](https://arxiv.org/abs/2401.17644)) | Production request traces from **regional Azure OpenAI GPT services** | 10.31M traces over 213 days | **2** | — | **P75 ≤ 4**; >35% single-request |
| **WildChat** ([arXiv 2405.01470](https://arxiv.org/abs/2405.01470), ICLR 2024) | Real ChatGPT conversations, opt-in consented | 1.04M conversations, 204,736 unique IPs | — | **2.52** | **3.7% exceed 10 turns** |
| **ShareChat** ([arXiv 2512.17843](https://arxiv.org/pdf/2512.17843)) | Chatbot conversations in the wild | — | **2.0** | 4.62 | — |

BurstGPT's own words: *"the distribution of conversation requests exhibits an exponential
decline, with a median of 2 and 75% of conversations with four or fewer requests"*, and
*"over 35% of conversations end with only one request."*

**They agree.** Three independent corpora, two of them at million-conversation scale, put
the median at 2 and the mass of the distribution below 5.

## 2. Education and tutoring — a different product mode, not a closer analogue

| Source | What it is | Depth |
|---|---|---|
| TeachLM (Oct 2025) | **Human** tutoring sessions, 100k hours | 150–160 turns |
| TeachLM, on LLMs | Where off-the-shelf models end a tutoring conversation | 30–80 turns |
| K-12 classroom pilot (Spring 2025) | Teacher-assigned student–AI activity | 1,479 conversations, 878 students |
| Misinformation-dialogue study | Assigned experimental sessions | 7,203 pairs, **mean 9 turns** |

**These are deeper, and the reason is the product mode rather than the subject.** Every one
is an *assigned* interaction — a tutoring session to complete, a classroom exercise, an
experimental protocol — where the participant is expected to keep going. Eulen is opened by
a student who wants something, and closed when they have it.

Treating 150-turn human tutoring as Eulen's baseline would be the weak analogy this file
exists to avoid. It is recorded because it bounds the other end: if Eulen ever becomes a
*guided tutoring* product rather than an assistant, the depth assumption changes with it,
and that is a product decision that would invalidate the economics below.

## 3. What this does *not* settle, and why it matters more than the median

**Cost depends on the tail, and the tail is exactly what nothing published pins down.**

A turn's cost rises with the conversation behind it, so the quantity the credit model needs
is not the median conversation length but the **turn-weighted mean depth** — the average
depth of a *turn*, which is dominated by long conversations because they contain many
turns. Fitting a power law to the published conversation-level statistics shows the
problem:

| Longest conversation modelled | Mean length | P(conv > 10 turns) | **Turn-weighted mean depth** |
|---|---|---|---|
| 20 turns | 1.95 | 1.9% | **2.8** |
| 50 turns | 2.23 | 2.8% | **4.7** |
| 100 turns | 2.42 | 3.1% | **7.3** |
| 200 turns | 2.59 | 3.2% | **11.7** |
| 400 turns | 2.74 | 3.3% | **18.9** |

Every row reproduces WildChat's published statistics — mean ≈ 2.5, about 3% of
conversations beyond 10 turns — and they differ only in how long the *longest*
conversations run. The turn-weighted depth swings **6.8×** across them, and that is the
number the economics is sensitive to.

**One real ceiling does bound it.** §8.1's context budget is 262,144 tokens and history
grows about 1,130 tokens a turn, so a conversation stops growing at roughly **285 turns**;
§8.4 evicts oldest-first beyond that and per-turn cost flattens. So the tail is bounded,
just not tightly enough for the published evidence alone to decide the question.

## 4. How this evidence is used

It is used to bound the interim decision and for nothing else:

- The break-even depth after the region-B reordering is **9 turns** at the default dial, 18
  and 19 at the other two (`REPORT.md` §9).
- Under every fitted distribution whose longest conversations stay under ~150 turns, the
  flat per-turn charge holds.
- It fails only in the fat-tail scenarios, and those are unfalsifiable from published data.

**So the conclusion is "no depth term yet, and here is the instrument that settles it"**,
not "conversations are short". `tools/ledger.py --report depth` reports the turn-weighted
mean depth directly, and the moment there is traffic it replaces this entire file.
