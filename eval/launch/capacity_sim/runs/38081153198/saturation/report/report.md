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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| open-0.5 | 0.5 | 27.5 [22.8, 32.2] | 126.7 [107.5, 137.9] | 468.4 [333.5, 653.8] | 725.0 [502.9, 785.0] | 56.7 [41.3, 70.2] | 2/177 | 0.0113 [0.0031, 0.0403] | 0 | 95 | 0% | 160.4 [142.5, 179.8] |
| open-1.0 | 1 | 34.5 [24.8, 44.2] | 354.5 [326.1, 387.8] | 748.8 [709.2, 802.7] | 854.0 [809.6, 866.5] | 258.5 [246.2, 289.2] | 21/357 | 0.0588 [0.0388, 0.0882] | 132 | 165 | 0% | 109.8 [98.5, 121.7] |
| open-1.5 | 1.5 | 36.3 [29.1, 43.6] | 930.6 [892.5, 956.8] | 1226.5 [1205.3, 1257.5] | 1309.5 [1274.0, 1343.3] | 909.8 [901.1, 915.1] | 53/537 | 0.0987 [0.0762, 0.1268] | 202 | 122 | 0% | 17.7 [11.0, 28.0] |
| open-2.5 | 2.5 | 42.8 [34.7, 50.9] | 1324.3 [1314.3, 1339.7] | 1579.5 [1561.2, 1615.6] | 1689.8 [1656.1, 1721.5] | 1210.9 [1204.3, 1221.8] | 32/581 | 0.0551 [0.0393, 0.0767] | 201 | 146 | 0% | – |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 165, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 150, "by_outcome": {"abandoned": 150}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 959}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 34.8, "driver": 46.3}, "max_cpu_percent": {"provider": 46.4, "driver": 87.7}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": null}` |
