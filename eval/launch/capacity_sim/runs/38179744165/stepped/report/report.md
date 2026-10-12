# Capacity simulation report

## Analytic model (default reasoning setting)

- Slot-seconds per turn: {'router': 20.12, 'answer': 151.98, 'memory_judge': 28.08, 'title_amortised': 5.03, 'total': 205.22}
- Break-even concurrent sessions at 200 slots: 195
- Tokens per minute at all 200 slots: {'prompt': 442975, 'output': 497143}

| demand | sessions | slots demanded | × of 200 | backlog growth (turns/min) |
|---|---|---|---|---|
| launch 100 | 100 | 102.6 | 0.513 | – |
| launch 200 | 200 | 205.2 | 1.026 | 1.5 |
| launch 300 | 300 | 307.8 | 1.539 | 31.5 |
| launch 500 | 500 | 513.0 | 2.565 | 91.5 |
| launch 900 | 900 | 923.5 | 4.617 | 211.5 |
| conservative_year1 | 1692 | 1736.1 | 8.681 | 449.1 |
| base_year1 | 5076 | 5208.4 | 26.042 | 1464.3 |
| base_mature | 42301 | 43404.1 | 217.02 | 12631.8 |
| optimistic_mature | 84601 | 86807.1 | 434.035 | 25321.8 |

## Scenario `stepped`

Runner: 8 logical CPUs, 15.7 GiB, revision `dd0f093ab770`, run `38179744165`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 13.2 [10.2, 16.3] | 134.1 [116.5, 157.0] | 393.9 [300.4, 509.7] | 555.7 [394.8, 809.4] | 58.3 [38.1, 61.3] | 1/109 | 0.0092 [0.0016, 0.0502] | 0 | 56 | 0% | 206.1 [180.4, 232.9] |
| step-100 | 100 | 26.4 [23.3, 29.5] | 125.3 [110.6, 137.6] | 529.6 [408.9, 663.4] | 769.5 [593.6, 790.8] | 59.7 [45.6, 86.5] | 0/215 | 0.0000 [0.0000, 0.0175] | 0 | 104 | 0% | 206.3 [186.5, 228.3] |
| step-200 | 200 | 56.4 [50.2, 62.6] | 124.5 [112.5, 138.7] | 426.7 [350.4, 480.0] | 648.8 [535.9, 853.5] | 59.5 [47.2, 68.4] | 4/466 | 0.0086 [0.0033, 0.0219] | 4 | 200 | 2% | 189.1 [177.3, 201.8] |
| step-300 | 300 | 55.8 [45.7, 65.8] | 242.4 [231.2, 256.4] | 578.1 [523.6, 643.0] | 782.7 [735.6, 912.6] | 182.3 [173.9, 191.2] | 1/448 | 0.0022 [0.0004, 0.0125] | 181 | 200 | 7% | 205.3 [191.8, 218.5] |
| step-400 | 400 | 56.5 [50.0, 63.0] | 325.5 [312.5, 336.5] | 623.9 [562.2, 690.9] | 906.1 [809.5, 1014.0] | 264.5 [258.3, 277.2] | 0/462 | 0.0000 [0.0000, 0.0083] | 358 | 200 | 51% | 197.2 [185.2, 211.1] |
| step-600 | 600 | 56.4 [52.6, 60.1] | 531.1 [522.2, 540.1] | 868.3 [805.3, 931.9] | 1051.6 [974.6, 1121.1] | 487.8 [480.9, 500.8] | 0/442 | 0.0000 [0.0000, 0.0086] | 400 | 200 | 71% | 193.1 [181.4, 206.5] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 17, "by_outcome": {"error:provider_unavailable": 17}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 72}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 37.0, "driver": 17.9}, "max_cpu_percent": {"provider": 58.2, "driver": 70.5}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
