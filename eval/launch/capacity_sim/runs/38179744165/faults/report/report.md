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

## Scenario `faults`

Runner: 8 logical CPUs, 15.7 GiB, revision `dd0f093ab770`, run `38179744165`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| healthy-150 | 150 | 40.0 [33.9, 46.1] | 136.1 [122.6, 150.4] | 518.1 [361.5, 587.4] | 731.6 [562.8, 829.3] | 59.4 [42.7, 84.8] | 2/206 | 0.0097 [0.0027, 0.0347] | 0 | 161 | 0% | 210.3 [192.1, 231.6] |
| busy-429-5pct | 150 | 42.6 [38.3, 46.9] | 125.5 [111.8, 141.7] | 476.4 [399.8, 531.6] | 712.7 [636.7, 915.3] | 54.5 [45.7, 82.8] | 6/414 | 0.0145 [0.0067, 0.0312] | 0 | 160 | 0% | 202.8 [189.2, 219.2] |
| outage | 150 | 25.3 [17.3, 33.4] | 265.3 [251.2, 288.5] | 574.7 [415.2, 816.6] | 853.4 [578.8, 992.2] | 240.1 [236.5, 309.4] | 2/98 | 0.0204 [0.0056, 0.0714] | 205 | 147 | 0% | 186.8 [161.2, 215.1] |
| recovered-150 | 150 | 39.4 [32.2, 46.6] | 135.9 [124.8, 143.3] | 467.2 [406.2, 597.3] | 769.8 [663.1, 845.2] | 61.6 [53.2, 80.8] | 4/665 | 0.0060 [0.0023, 0.0154] | 224 | 200 | 1% | 208.8 [197.1, 220.5] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 3, "by_outcome": {"error:provider_unavailable": 3}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 15}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 36.1, "driver": 19.0}, "max_cpu_percent": {"provider": 99.3, "driver": 80.4}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
