# The memory gold set (§10.13's memory arm, B6)

This directory is what §11.5's memory parameters — the per-turn cap, the ranking weights, the
embedding model and its dimensionality, the per-user ceiling and the extraction-prompt design —
are measured against. `PREREGISTRATION.md` fixed the rules before anything was measured;
`eval/launch/memory_parameters.json` is the decision record those rules produced.

```
uv run python -m tools.retrieval_eval --tier 1          # every merge: the memory arm is part of it
uv run python -m tools.memory_eval report --check       # the decision record derives from the evidence
```

The live measurement (`tools.memory_eval measure`) spends provider credit and runs only on an
explicit CI dispatch (`memory_eval`), never on a push.

## Files

| File | What it holds |
|---|---|
| `v1/personas.jsonl` | 16 students, each with 30 facts: content, category, what it depends on, age in days, and whether it is a standing preference |
| `v1/queries.jsonl` | 160 queries in each student's language, labelling the facts a good answer would use; 32 cross-language queries as a reported slice |
| `v1/extraction.jsonl` | 144 extraction-judge cases (the 128 baseline plus the 16 `split: confirm` D10 cases): the message, its earlier turns, any extra stored fact, and what a correct judge does |
| `v1/manifest.json` | The version, and the Tier-1 floors the memory arm gates on |
| `v1/evidence/` | Written by the live measurement: each candidate model's vectors, the Postgres lexemes, the latency and storage timings, and every judge call |
| `split_register.json` | Which split may still carry evidence: `tune` (tuning), `holdout` and `confirm` (spent — D3, D10, D11), and the sealed `v2` confirmation split (unread, to be frozen by digest before its one read) |

The register is enforced, not remembered: `tools.memory_eval measure` refuses a spent split unless
the second look is declared, and refuses `--extraction sealed` until `v2.freeze.json` pins it
(`PREREGISTRATION.md` D12).

## What this set is, stated plainly

- **Authored, not collected.** Eulen has no production memory store to sample, and a student's
  remembered facts would not be committable if it had. The set was written for B6 on
  2026-10-03 by the agent doing the work, in the voice of students at Jordanian universities,
  half in English and half in Arabic. It is a substitute for real stores, and the honest way to
  replace it is a sample of real, consented stores.
- **Its author also labelled it.** Queries were written to need a fact without repeating its
  words where a student would not, but the same hand wrote both, so the set measures regression
  well and difficulty less well — the limitation `eval/gold/README.md` names for title-as-query.
- **Ages are authored.** What a student is doing this term is recent and what they did before
  is older, so a fact's age carries information about its relevance by construction. The recency
  weight the set supports is read with that in mind.
- **Standing preferences are relevant to every query of their student**, at a lower grade than
  the fact a question is about, because how a student wants every answer shaped governs every
  answer. A ranking that never surfaces them is penalised for it.
- **A store grows with other students' facts.** Growing a store to the ceiling by adding facts
  of other students in the same language makes ranking harder the way a real store's growth
  does; none of them is ever labelled relevant.
