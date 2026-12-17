# Evaluator audit — pre-registration of the judge re-run

Written 2026-10-22, after judge pass 1 was voided under V1 (`void-judge-pass-1/result.md`) and
before the second judge pass runs. The founder decided the re-run on 2026-10-22.

Everything in `preregistration.md` (SHA-256 `f01a76193c3015487924ad5f2955fa53b0ac9a2ad3d83523a3dee365da498f37`) applies unchanged: the four voiding criteria,
the ten V3 sample ids, what follows from each outcome, what is reported but not decisive, and the
procedure. This file changes only the following.

- **The judge side is a fresh `tools.judge_validation emit` over the same 40 samples,** from the
  same answers and code. Its sheet must be byte-identical to the one the raters scored, or V1 fires.
- **The evaluator side is reused.** The first evaluator, the second evaluator and the V3 repeat
  scored before either judge pass and never saw a judge score. Their files are the ones
  `void-judge-pass-1/result.md` describes, unchanged.
- **V2 and V3 were computed before this file was written** (0.95 and 0.95). They compare raters with
  one another, involve no judge score, and are carried over as computed.
- **If the second pass also leaves a judgment unscored, V1 fires again** and the measurement is void.
  No third pass runs without a founder decision.
