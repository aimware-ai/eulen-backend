# What a turn gets back from earlier in its conversation, measured (§8.6, §10.12)

A long conversation is sent as a summary and its last six messages. `eulen/chat/recall.py` puts
back the original words of older messages, and the passages older answers cited, when a message
needs them. This directory measures whether it brings back the right ones, how often it brings back
something nobody needed, and what it costs.

```
uv run python -m tools.context_eval --output eval/context/results-<date>.json
```

Free and deterministic. `tests/tools/test_context_eval.py` fails if the shipped code stops
producing the recorded numbers (latency aside).

## How

**The conversation.** One per language: the first recorded question-and-answer pairs of
`eval/gold/v2`, in order, as if one student had asked them all. They are the answers generated on
2026-10-22, pinned unchanged in `answers-2026-10-22.jsonl` when the gold set's answers were
regenerated (2026-12-12), because every probe asks for words one of these answers holds. 82 messages each, 14,684 tokens in
English and 26,239 in Arabic, 41 unrelated subjects. The answers are the product's own.

**The probes.** `probes-v1.jsonl`, 24 per language. Each is a short follow-up about one earlier
answer, with the exact words from that answer it needs. Half (`tune`) were used to choose the
threshold and half (`held_out`) were not.

## Results, 2026-12-24

**Are the needed words in front of the model?** Out of 12 in each cell. Tokens are the
conversation's share of the prompt, averaged over the probes.

| | Last six messages | With recall | Whole conversation |
|---|---|---|---|
| English, tune | 0 | 11 | 12 |
| English, held out | 1 | 12 | 12 |
| Arabic, tune | 0 | 11 | 12 |
| Arabic, held out | 1 | 11 | 12 |
| Tokens, English | 1,042 | 1,408 to 1,409 | 14,684 |
| Tokens, Arabic | 1,300 | 1,713 to 1,875 | 26,239 |

The first column leaves out the summary, which takes a model call to write. It is a floor for what
a turn had before, not a measurement of it.

**Does the cited source come back?** Over the probes about one of the last 20 answers that cited
something: 10 of 12 in English and 12 of 13 in Arabic. Of 30 passages shown, 27 were from the
answer the question was about.

**And in a conversation that has only begun?** One answer, what it cited, and then the probe: the
source came back for 10 of 12 in English and 11 of 13 in Arabic. The other 229 messages, each after
every third answer, brought a source back 26 times in 1,602. Before a word's rarity was judged
against at least ten texts (`lexical.SMALLEST_COLLECTION`), these were 9 of 25 and 25 in 1,602: the
first version was measured on long conversations only, and missed this.

**Does a message that needs nothing get nothing?**

| | Earlier messages shown | Cited passages shown | Average tokens added |
|---|---|---|---|
| Conversational turns, English (50) | 3 | 3 | 46 |
| Conversational turns, Arabic (50) | 3 | 2 | 43 |
| Questions on a new subject, English (65) | 0 | 1 | 2 |
| Questions on a new subject, Arabic (64) | 3 | 5 | 66 |

Some of these are not mistakes: "hello, how does the immune system recognise viruses?" is
counted here, and the conversation had discussed immunity.

**How long does it take?** One pass over the compacted span: median 29 ms in English and 39 ms in
Arabic on a developer machine, on a worker thread.

## Choosing the threshold

`MINIMUM_SHARE` is how much of a question an old text must account for. Found, out of 48, against
the messages that were shown something they did not need (100 conversational, 129 on a new subject):

| Threshold | Found | Conversational | New subject |
|---|---|---|---|
| 0.3 | 48 | 28 | 12 |
| **0.4** | **45** | **14** | **3** |
| 0.5 | 42 | 8 | 1 |
| 0.6 | 34 | 4 | 0 |
| 0.7 | 27 | 4 | 0 |

This was swept before the last words were added to `recall._TALK_WORDS`, which brought 14 down to 6
at 0.4 and changed nothing found.

## What these numbers do not show

- **The probes were written by the agent that built this, having read the answers.** They name
  their subject, as a student usually does. One that says only "that study from before" finds
  nothing.
- **The conversational set helped choose the words that are ignored**, so its 6 in 100 is a
  fitted figure. The new-subject questions were not used for that.
- **The conversation is made of unrelated subjects.** A thesis thread returns to one subject for
  months, its messages share more words, and choosing between them is harder.
- **Having the words is not using them.** Whether answers improve needs the served model:
  `--live`, below.

## With the served model

```
uv run --env-file .env python -m tools.context_eval --live <dollars> --output eval/context/live-<date>.json
```

Writes each conversation's notes with the old compaction instruction and the new one, and answers
every probe from each, with and without recall, and from the whole conversation. It costs money, and
it has not been run: the new instruction's effect on answers is unmeasured.
