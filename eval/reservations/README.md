# Reservations: the evidence

Everything behind `EULEN_BACKEND_ARCHITECTURE.md` §32.108, §32.109 and §32.110. The review of
Cohere's terms is `COHERE_TERMS.md`.

| Path | What it is | How it is reproduced |
|---|---|---|
| `AUDIT.md` | The findings, each traced to code | By reading the code it cites |
| `PROTOCOL.md` | What must be measured on the served route, with its decision rules, written first | n/a |
| `RESULTS.md` | What the paid measurements found, what they cost, and what remains unproven | From the evidence below |
| `hold_validation.json` | How often holds and predictions are exceeded by work they were not derived from | `python -m tools.hold_validation --out eval/reservations/hold_validation.json` |
| `activation/` | What activating the reranker and page embedder measured, and what fell short | Raw evidence, read through its `README.md` |
| `calibration_pilot/<run>/` | The 12-turn run that proved the calibration harness before the full run | Raw evidence |
| `recorded/report.json` | Statistics over provider usage this repository already holds | `python -m tools.reservation_evidence derive` (`--check` verifies) |
| `simulation/report.json` | The two ceiling gates compared on real turns, from a fixed seed | `python -m tools.reservation_simulation run` (`--check` verifies) |
| `probe/<run>/journal.jsonl` | Every request and raw provider response of a paid measurement | Raw evidence: it is the measurement |
| `probe/<run>/report.json` | That run's results under `PROTOCOL.md`'s rules | Derived from the journal by the tool |

The first two reports spend nothing and call no provider. A `probe/` directory exists only after a
paid run approved by the founder, and is committed by CI to `reservation-evidence/<run>`, without
headers or credentials.

The call-shape record predictions read is in `eulen/accounts/pricing/call_shapes/`.
