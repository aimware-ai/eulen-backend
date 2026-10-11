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

Runner: 8 logical CPUs, 15.7 GiB, revision `c4b2f6ae40c5`, run `38167503259`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| healthy-150 | 150 | 44.2 [40.2, 48.2] | 121.2 [106.3, 136.1] | 446.1 [347.3, 530.3] | 618.1 [513.7, 882.3] | 71.6 [49.9, 84.7] | 4/221 | 0.0181 [0.0071, 0.0456] | 0 | 140 | 0% | 188.1 [169.3, 207.7] |
| busy-429-5pct | 150 | 40.0 [34.5, 45.5] | 126.3 [114.0, 135.6] | 608.5 [400.3, 762.5] | 834.6 [797.0, 1159.6] | 73.5 [51.6, 131.3] | 3/397 | 0.0076 [0.0026, 0.0220] | 0 | 136 | 0% | 174.6 [160.9, 189.2] |
| outage | 150 | 24.3 [14.0, 34.6] | 762.7 [736.2, 778.5] | 1060.5 [928.5, 1147.3] | 1238.8 [1060.5, 1372.5] | 732.0 [725.6, 738.6] | 2/103 | 0.0194 [0.0053, 0.0680] | 122 | 119 | 0% | 141.3 [117.4, 167.4] |
| recovered-150 | 150 | 21.6 [6.9, 36.2] | 145.4 [129.3, 160.3] | 628.1 [546.2, 694.0] | 738.5 [701.0, 1082.6] | 457.9 [387.4, 512.7] | 3/352 | 0.0085 [0.0029, 0.0248] | 159 | 159 | 0% | 162.6 [150.7, 176.5] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 159, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 8, "by_outcome": {"error:provider_unavailable": 8}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 32}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 21.1, "driver": 15.0}, "max_cpu_percent": {"provider": 60.2, "driver": 67.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
