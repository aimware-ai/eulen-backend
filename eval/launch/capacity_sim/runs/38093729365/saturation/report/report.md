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

## Scenario `saturation`

Runner: 8 logical CPUs, 15.7 GiB, revision `96a37291dc45`, run `38093729365`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| open-0.5 | 0.5 | 28.3 [23.7, 32.9] | 118.6 [103.1, 125.6] | 437.7 [335.2, 574.0] | 820.9 [525.5, 871.9] | 63.5 [46.8, 75.5] | 2/177 | 0.0113 [0.0031, 0.0403] | 0 | 94 | 0% | 183.5 [166.4, 201.6] |
| open-1.0 | 1 | 37.3 [33.5, 41.2] | 318.3 [291.8, 331.2] | 651.2 [596.9, 702.1] | 732.9 [711.9, 805.2] | 205.5 [193.8, 215.3] | 20/373 | 0.0536 [0.0350, 0.0814] | 118 | 166 | 0% | 152.1 [142.0, 163.2] |
| open-1.5 | 1.5 | 39.7 [35.0, 44.3] | 793.5 [772.3, 815.6] | 1160.8 [1126.2, 1216.7] | 1334.1 [1254.2, 1351.4] | 749.3 [734.2, 779.9] | 61/536 | 0.1138 [0.0896, 0.1435] | 203 | 130 | 0% | 135.7 [128.4, 143.5] |
| open-2.5 | 2.5 | 43.7 [37.6, 49.8] | 1477.8 [1453.0, 1503.5] | 1771.1 [1759.0, 1775.7] | 1794.5 [1783.3, 1797.0] | 1609.1 [1594.1, 1641.2] | 778/1435 | 0.5422 [0.5163, 0.5678] | 210 | 144 | 0% | 124.0 [118.2, 129.9] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 166, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 892, "by_outcome": {"abandoned": 892}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | **no** | `{"reserved_after_drain": 81}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 1685}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 29.5, "driver": 45.7}, "max_cpu_percent": {"provider": 42.3, "driver": 91.4}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
