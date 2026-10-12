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

Runner: 8 logical CPUs, 15.7 GiB, revision `c4b2f6ae40c5`, run `38167503259`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 12.5 [9.3, 15.7] | 121.3 [102.4, 147.4] | 545.6 [381.4, 666.9] | 691.3 [547.8, 729.6] | 44.4 [37.8, 52.7] | 1/103 | 0.0097 [0.0017, 0.0530] | 0 | 56 | 0% | 218.8 [190.1, 250.1] |
| step-100 | 100 | 28.8 [25.5, 32.0] | 118.8 [110.6, 139.6] | 385.5 [339.8, 491.2] | 584.7 [456.2, 598.4] | 64.1 [47.1, 83.1] | 0/228 | 0.0000 [0.0000, 0.0166] | 0 | 97 | 0% | 191.4 [175.1, 210.2] |
| step-200 | 200 | 57.9 [52.2, 63.5] | 131.9 [120.7, 142.4] | 480.9 [436.0, 535.9] | 774.5 [599.7, 836.3] | 54.0 [43.7, 65.1] | 1/470 | 0.0021 [0.0004, 0.0120] | 0 | 186 | 0% | 172.2 [161.0, 185.5] |
| step-300 | 300 | 67.2 [60.8, 73.7] | 185.8 [178.5, 193.3] | 557.3 [452.0, 607.2] | 824.7 [673.4, 917.6] | 134.6 [126.3, 138.7] | 1/545 | 0.0018 [0.0003, 0.0103] | 70 | 200 | 80% | 175.2 [163.7, 187.3] |
| step-400 | 400 | 72.4 [65.7, 79.1] | 249.1 [238.9, 261.4] | 555.2 [493.8, 635.3] | 829.5 [726.1, 994.0] | 194.6 [188.5, 205.1] | 1/574 | 0.0017 [0.0003, 0.0098] | 163 | 200 | 73% | 162.2 [151.7, 174.1] |
| step-600 | 600 | 69.4 [63.2, 75.6] | 427.2 [419.1, 435.3] | 704.4 [651.9, 757.8] | 907.6 [830.0, 993.6] | 365.7 [359.4, 369.6] | 0/540 | 0.0000 [0.0000, 0.0071] | 210 | 200 | 44% | 160.3 [150.3, 171.0] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 15, "by_outcome": {"error:provider_unavailable": 15}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 44}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 38.6, "driver": 19.0}, "max_cpu_percent": {"provider": 58.6, "driver": 79.5}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
