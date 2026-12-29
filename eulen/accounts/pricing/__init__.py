"""Pricing — what every call Eulen makes costs, and what a student is charged for it.

§18.3, §18.5, §18.11. Established with the exact-cost ledger (§32.75).

One credit is $0.001 of cost (`units`). Every rate lives in the append-only, effective-dated
catalog (`catalog.toml`, pinned by `catalog.lock`), priced by the model that served a call or
the vendor unit it consumed (`meter`); a process refuses to start beside a configured model it
cannot price (`readiness`). What work is predicted to cost is a calibrated percentile
(`holds`, `calibration/`); the most a call can cost is its hard bound (`bounds`).

Owns no table: what is charged is written by the rest of `eulen.accounts` to `ledger_lines`
(§25.2). A subpackage of `accounts` because §1 assigns §18 to that area.
"""
