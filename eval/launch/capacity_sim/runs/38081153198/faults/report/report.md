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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| healthy-150 | 150 | 42.0 [36.4, 47.6] | 137.9 [121.8, 154.9] | 485.5 [393.1, 580.2] | 682.2 [535.2, 858.0] | 60.2 [49.6, 72.0] | 1/214 | 0.0047 [0.0008, 0.0260] | 0 | 131 | 0% | 153.1 [137.7, 171.2] |
| busy-429-5pct | 150 | 36.2 [32.6, 39.8] | 144.3 [136.3, 159.8] | 512.0 [432.6, 560.0] | 691.7 [616.8, 848.1] | 51.0 [39.8, 77.2] | 12/373 | 0.0322 [0.0185, 0.0554] | 0 | 133 | 0% | 171.9 [157.8, 186.8] |
| outage | 150 | 28.0 [15.3, 40.7] | 168.9 [137.0, 202.3] | 511.7 [367.2, 612.9] | 676.1 [505.6, 785.5] | 61.9 [57.7, 79.4] | 726/822 | 0.8832 [0.8595, 0.9034] | 105 | 127 | 0% | – |
| recovered-150 | 150 | 36.8 [32.8, 40.7] | 138.5 [127.1, 149.7] | 475.5 [373.2, 620.3] | 738.9 [678.1, 765.6] | 53.0 [45.6, 60.8] | 0/619 | 0.0000 [0.0000, 0.0062] | 111 | 144 | 0% | 167.5 [156.7, 178.9] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 153, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 4, "by_outcome": {"abandoned": 4}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 7}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 27.8, "driver": 44.0}, "max_cpu_percent": {"provider": 40.1, "driver": 81.6}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
