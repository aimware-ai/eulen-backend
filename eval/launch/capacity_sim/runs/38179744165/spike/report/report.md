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

## Scenario `spike`

Runner: 8 logical CPUs, 15.7 GiB, revision `dd0f093ab770`, run `38179744165`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-100 | 100 | 27.3 [24.0, 30.6] | 130.4 [113.4, 143.7] | 406.3 [327.0, 506.5] | 636.3 [458.9, 879.0] | 60.2 [41.0, 96.1] | 0/183 | 0.0000 [0.0000, 0.0206] | 0 | 102 | 0% | 190.0 [171.4, 210.3] |
| burst-800 | 800 | 58.8 [50.2, 67.5] | 675.6 [666.5, 683.3] | 996.8 [970.2, 1038.5] | 1254.5 [1195.7, 1325.2] | 691.2 [686.8, 697.0] | 8/1386 | 0.0058 [0.0029, 0.0114] | 399 | 200 | 72% | 209.5 [201.7, 216.9] |
| recovery-100 | 100 | 42.4 [31.9, 52.8] | 168.2 [149.3, 179.5] | 766.6 [733.2, 798.2] | 901.9 [852.5, 1020.7] | 611.4 [592.7, 628.3] | 6/598 | 0.0100 [0.0046, 0.0217] | 401 | 200 | 11% | 198.6 [187.9, 209.7] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 14, "by_outcome": {"error:provider_unavailable": 14}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 158}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 33.0, "driver": 18.9}, "max_cpu_percent": {"provider": 41.8, "driver": 85.7}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
