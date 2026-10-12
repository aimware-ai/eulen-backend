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

Runner: 8 logical CPUs, 15.7 GiB, revision `96a37291dc45`, run `38093729365`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| healthy-150 | 150 | 39.6 [30.7, 48.5] | 138.9 [128.7, 154.3] | 493.0 [393.2, 614.1] | 662.1 [594.6, 891.8] | 52.1 [42.3, 88.4] | 1/192 | 0.0052 [0.0009, 0.0289] | 0 | 121 | 0% | 183.2 [165.5, 201.5] |
| busy-429-5pct | 150 | 38.2 [32.2, 44.2] | 159.1 [142.2, 174.4] | 541.7 [440.8, 676.4] | 841.0 [723.4, 865.0] | 47.6 [39.0, 58.2] | 19/389 | 0.0488 [0.0315, 0.0750] | 0 | 136 | 0% | 202.8 [187.7, 219.9] |
| outage | 150 | 24.0 [19.8, 28.2] | 218.5 [185.6, 239.0] | 538.1 [411.1, 657.3] | 705.8 [537.8, 807.2] | 48.6 [35.3, 55.8] | 764/858 | 0.8904 [0.8678, 0.9096] | 100 | 123 | 0% | 207.2 [178.2, 239.1] |
| recovered-150 | 150 | 37.8 [31.8, 43.7] | 138.8 [129.0, 150.0] | 416.7 [375.9, 462.4] | 706.7 [547.3, 829.8] | 52.5 [45.1, 61.7] | 1/634 | 0.0016 [0.0003, 0.0089] | 101 | 144 | 0% | 170.1 [160.7, 180.4] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 151, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 1, "by_outcome": {"abandoned": 1}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 4}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 31.3, "driver": 45.0}, "max_cpu_percent": {"provider": 43.7, "driver": 57.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
