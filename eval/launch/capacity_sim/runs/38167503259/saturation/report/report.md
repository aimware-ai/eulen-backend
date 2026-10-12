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

Runner: 8 logical CPUs, 15.7 GiB, revision `c4b2f6ae40c5`, run `38167503259`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| open-0.5 | 0.5 | 27.5 [23.9, 31.1] | 122.6 [106.1, 140.9] | 641.0 [366.6, 727.3] | 762.1 [681.4, 886.4] | 45.3 [38.6, 58.1] | 1/177 | 0.0056 [0.0010, 0.0313] | 0 | 103 | 0% | 219.6 [197.4, 245.6] |
| open-1.0 | 1 | 60.7 [55.2, 66.2] | 124.5 [114.4, 137.1] | 413.0 [353.6, 536.2] | 715.1 [557.7, 872.1] | 43.8 [39.4, 63.9] | 2/368 | 0.0054 [0.0015, 0.0196] | 0 | 185 | 0% | 168.1 [155.2, 182.0] |
| open-1.5 | 1.5 | 65.8 [60.3, 71.3] | 250.0 [238.6, 257.7] | 490.5 [449.6, 537.4] | 818.8 [640.8, 947.4] | 201.1 [196.7, 206.0] | 3/520 | 0.0058 [0.0020, 0.0168] | 168 | 199 | 0% | 162.5 [152.1, 173.7] |
| open-2.5 | 2.5 | 66.5 [59.4, 73.6] | 655.8 [632.4, 674.1] | 1015.0 [962.1, 1045.1] | 1273.3 [1187.9, 1396.2] | 775.7 [770.5, 782.8] | 4/1432 | 0.0028 [0.0011, 0.0072] | 209 | 200 | 19% | 167.1 [160.0, 173.9] |
| arrivals-stopped | 0 | 44.5 [21.4, 67.6] | – | – | – | – | 0/0 | – | 211 | 200 | 0% | – |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 13, "by_outcome": {"error:provider_unavailable": 13}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 173}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 40.1, "driver": 20.0}, "max_cpu_percent": {"provider": 56.6, "driver": 64.0}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
