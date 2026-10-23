# The router's retrieval decision, measured (§10.2)

`tools/router_eval.py` drives the shipping router path over three sets and asks one thing of each
case: did the classification say retrieve when it should, and not retrieve when it should not?
The founder asked for this follow-up on 2026-10-21, after the gold generation of that day found
research questions answered without retrieval.

| Set | Cases | Expected |
|---|---|---|
| `gold` | the 211 questions of `eval/gold/v2` | retrieve |
| `c4` | C4's 500 authored research queries (tuning, held-out, confirm) | retrieve |
| `conversational` | `conversational-v1.jsonl`, 100 turns (50 en, 50 ar) authored for this measurement and labelled by construction; some carry the exchange they refer to | 62 not to retrieve, 38 to retrieve |

`conversational-v1.jsonl` was written by the agent that ran the measurement, not drawn from student
traffic. Its labels follow the policy the revised instruction states, so it shows that the
instruction does what it says. It is not independent evidence that the policy is right. `gold`
and `c4` were written before either instruction and carry no such caveat.

## Before and after the 2026-10-22 revision

Both arms ran the same 811 cases concurrently on 2026-10-22, from clean commits:

- `baseline-2026-10-22`, at `e6ab6c4`, uses the instruction as it shipped;
- `revised-2026-10-22`, at `7b3b311`, uses `eulen/knowledge/routing.py` as revised.

Each case is a first message from a fresh Escape student, with the escalation clause sent. Recall
is the share retrieved where retrieval was expected. Specificity is the share not retrieved
where it was not.

| Set | Recall before | Recall after | Specificity before | Specificity after |
|---|---|---|---|---|
| gold en | 0.925 (8 missed) | **1.0** | | |
| gold ar | 1.0 | **1.0** | | |
| c4 en | 0.859 (35 missed) | **1.0** | | |
| c4 ar | 0.884 (29 missed) | **0.996** (1) | | |
| conversational en | 0.684 | **1.0** | 0.806 | **0.903** |
| conversational ar | 0.579 | **1.0** | 0.871 | **0.935** |

The revision retrieves for research questions it used to miss, and it also over-retrieves less.
Before, "what is osmosis?", a greeting carrying a question, and a follow-up that opens a new topic
were classified as conversation, while study planning and requests about the chat were retrieved
for. After, the remaining errors are:
- one Arabic C4 query about preparing a study plan, which reads like study planning;
- "keep your answers shorter" in both languages;
- "which of those three is the most important?" in both languages;
- "hello again :)".

**Runaways.** Two baseline cases (C4, one per language) generated to the rung's 16,000-token cap.
Their turns waited 208 s and 292 s, then fell back. The revised arm had none, and its longest
answer was 1,199 tokens. Zero in 811 bounds the rate below about 0.4%, not at zero. So the router
now also carries its own output bound of 4,096 tokens (`inference_max_output_tokens_router`,
founder decision 2026-10-22).

**Cost and latency.** Each arm cost about $0.09. Latency is measured under the load of the other
runs that shared the provider that night, so compare it between the two arms, not with production.
On gold and C4 the median held and the p95 fell (C4 English 20.3 s to 14.7 s). On the
conversational turns both rose (median English 5.1 s to 8.2 s, Arabic 5.4 s to 7.0 s), where more
answers now say to retrieve and therefore carry retrieval terms.

## Files

| File | What it holds |
|---|---|
| `conversational-v1.jsonl` | The conversational set: id, language, category, label, text, optional history |
| `<arm>.json` | One arm's provenance (commit, model, instruction and schema digests, price version) and its summary per set and language |
| `runs/<arm>.jsonl` | One line per case: the decision, whether it fell back, the router calls' tokens and the latency |
