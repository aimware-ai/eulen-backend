# Is this message about the university, and what is it then told?

Measures `eulen/inference/campus.py` (`EULEN_BACKEND_ARCHITECTURE.md` §8.3.2). Free, offline and
deterministic: no provider, no database.

```
uv run --frozen python -m tools.campus_eval --probes eval/campus/heldout-v3.jsonl
```

## The probe sets

| Set | About the university | Not | Written |
|---|---|---|---|
| `probes-v1` | 84 | 56 | with the rules, by their author |
| `heldout-v1` | 120 | 60 | without sight of the rules |
| `heldout-v2` | 120 | 80 | without sight of the rules or the other sets |
| `heldout-v3` | 120 | 80 | the same |

Half of each is Arabic, mostly Jordanian dialect. The held-out sets were written by a language model
playing different students, not collected from real ones. Every run also reads 311 messages that are
known to be about something else: the 100 of `eval/router/conversational-v1.jsonl` and the
211 queries of `eval/gold/v2/pairs.jsonl`.

## Results, 2026-12-22

**The first reading of each held-out set, before anything was changed for it**, is the honest one:

| Set, read blind | Read as about the university | Wrongly read as about it |
|---|---|---|
| `heldout-v1` | 71 of 120 (59%) | 3 of 60 |
| `heldout-v2` | 83 of 120 (69%) | 13 of 80 |
| `heldout-v3` | **96 of 120 (80%)** | 14 of 80 |

The rules were widened after each reading, so a set stops being evidence once it has been read. The
figures after the last change, which the suite holds as a floor, are higher and say only that
nothing has regressed. Expect about four in five on questions nobody has seen.

Over the 31 bundled universities, where one holds a fact on the subject asked, the block carries one
in 2,027 of 2,285 cases of `heldout-v3` (89%; most of the rest are misread or not read at all). The
block is 392 tokens at the median, 833 at the 95th percentile and 1,325 at the largest.

**A miss** is answered without the block, as every such question was before it existed. **A wrong
reading** adds about 400 tokens the answer does not need; the block tells the model to use it only
where the question is about the university.

## What this does not show

Whether answers are better. That needs the live model, costs money and has not been run. What is
shown is that the right rule is in front of the model when it is asked for, and with which page.
