# What activating the reranker and page embedder measured

Rules were written first (`PREREGISTRATION.md`). Raw evidence is beside this file.

## Reranker: `cohere/rerank-5-fast`

`rerank-42764194936/report.json`, nDCG@10 on the 211-pair gold set, with and without the stage:

| | Without | Difference | 95% interval |
|---|---|---|---|
| Both languages | 0.751 | **+0.048** | +0.014 to +0.082 |
| Arabic (105 pairs) | | **+0.100** | +0.048 to +0.150 |
| English (106 pairs) | | -0.004 | -0.045 to +0.039 |

Timing on production-sized requests of 40 documents (`../probe/42761682558/`): 0.33 s median in
English, 0.42 s in Arabic, 0.56 s at worst, against a 5 s limit. The gateway billed at most 1.08× the
estimate, against 1.25× allowed.

**The written rule was not met for English.** It required the lower end of each language's interval
to stay above -0.01, and English's is -0.045. The stage does not measurably help or hurt English, and
106 pairs cannot show a difference that small: about 1,800 would be needed. The rule was not changed
after seeing this. The founder's brief of 2026-11-10 directs activation, so it is active in both
languages, and this is recorded as what it is: a directive on neutral English evidence, not a
passed test. `rerank-42761682558/` is the same comparison at nDCG@8, the harness's default, run
before the depth was corrected to the registered 10. It shows the same thing.

## Page embedder: `cohere/embed-5-fast`

`pixel-42792169384.json` and `pixel-decision-42792169384.json`, on the 26 registered documents:

| nDCG@10 against text | Difference | 95% interval |
|---|---|---|
| `visual+text`, both languages | **+0.179** | +0.125 to +0.235 |
| `visual+text`, English | **+0.189** | +0.066 to +0.274 |
| `visual+text`, Arabic | **+0.175** | +0.115 to +0.244 |
| `fusion+text`, both languages | **+0.147** | +0.105 to +0.194 |

The registered rule passes on both arms. The decision file names `fusion+text` because that is the
harness's first hypothesis. Production ranks with `visual+text` (`VisualPageSource`), the arm the
first confirmatory run adopted and the larger gain here, and it passes the same rule.

**One departure from the registration, stated here.** OCR is not available in this measurement: no
OCR credential is held in CI. Pages with no text layer (104 of 837) stayed in the corpus, unread, and
the 9 queries answered only on such a page were not scored. The text arm cannot find those pages and
a visual arm can only be distracted by them, so the comparison is fair to the text arm.

`../../stop/validation/evidence/visual-42785500903-1.jsonl` is the transport proof: a real page image
was read as pixels (1,790 tokens) and returned 2,048 dimensions.

**Two defects these runs found and fixed before anything was switched on.** The gateway names a model
by its upstream's name, so the client's strict check would have refused every page and fallen back to
the old ranking without anyone noticing. And the embedder refuses input of 131,072 characters or more
whatever its token count, so a long text is also cut at a character limit.
