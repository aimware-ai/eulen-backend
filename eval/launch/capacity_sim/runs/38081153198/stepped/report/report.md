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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 12.1 [10.4, 13.9] | 126.9 [111.1, 149.0] | 520.3 [354.6, 718.2] | 727.4 [526.5, 774.8] | 54.1 [39.8, 93.6] | 3/97 | 0.0309 [0.0106, 0.0870] | 0 | 53 | 0% | 184.9 [153.9, 220.4] |
| step-100 | 100 | 28.4 [23.0, 33.7] | 134.2 [120.5, 144.6] | 423.4 [360.6, 658.4] | 817.9 [583.2, 897.9] | 54.8 [40.4, 71.5] | 4/219 | 0.0183 [0.0071, 0.0460] | 0 | 98 | 0% | 158.9 [143.5, 174.9] |
| step-200 | 200 | 38.0 [33.1, 42.9] | 207.3 [186.9, 248.2] | 562.8 [490.2, 719.5] | 824.3 [729.6, 883.4] | 59.2 [43.5, 99.9] | 5/317 | 0.0158 [0.0068, 0.0364] | 0 | 134 | 0% | 154.6 [142.4, 166.9] |
| step-300 | 300 | 47.0 [39.4, 54.6] | 269.4 [248.8, 286.6] | 697.5 [580.7, 754.3] | 849.7 [783.3, 898.6] | 163.3 [149.3, 177.8] | 19/380 | 0.0500 [0.0322, 0.0768] | 66 | 159 | 0% | 140.9 [129.4, 153.5] |
| step-400 | 400 | 49.1 [41.3, 56.9] | 365.2 [342.9, 386.7] | 632.5 [592.6, 654.0] | 728.3 [671.2, 848.1] | 263.5 [254.6, 276.3] | 26/399 | 0.0652 [0.0449, 0.0938] | 164 | 166 | 0% | 117.7 [106.7, 129.7] |
| step-600 | 600 | 43.2 [37.6, 48.9] | 649.1 [633.8, 666.3] | 956.3 [890.9, 978.7] | 1023.9 [981.7, 1046.9] | 514.6 [509.9, 519.5] | 0/349 | 0.0000 [0.0000, 0.0109] | 208 | 157 | 0% | 47.6 [37.8, 58.8] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 190, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 97, "by_outcome": {"abandoned": 97}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 140}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 27.3, "driver": 44.2}, "max_cpu_percent": {"provider": 39.1, "driver": 88.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
