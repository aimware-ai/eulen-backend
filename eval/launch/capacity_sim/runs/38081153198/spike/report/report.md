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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-100 | 100 | 24.5 [21.6, 27.4] | 144.8 [122.1, 165.9] | 549.0 [447.3, 650.7] | 849.6 [562.9, 871.7] | 64.7 [46.1, 99.7] | 4/157 | 0.0255 [0.0100, 0.0637] | 0 | 97 | 0% | 152.2 [135.8, 170.5] |
| burst-800 | 800 | 37.8 [31.2, 44.3] | 880.5 [864.1, 896.1] | 1219.3 [1197.4, 1240.5] | 1364.5 [1335.2, 1402.0] | 881.5 [872.5, 891.7] | 92/1150 | 0.0800 [0.0657, 0.0971] | 210 | 200 | 3% | 120.3 [113.2, 127.8] |
| recovery-100 | 100 | 37.2 [31.1, 43.3] | 149.8 [137.6, 170.3] | 847.2 [677.4, 892.4] | 1044.9 [926.4, 1126.6] | 597.5 [411.2, 724.0] | 3/519 | 0.0058 [0.0020, 0.0169] | 210 | 152 | 0% | 164.6 [153.4, 175.7] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | **no** | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 107}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 103, "by_outcome": {"error:provider_unavailable": 6, "abandoned": 97}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 599}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 28.5, "driver": 44.9}, "max_cpu_percent": {"provider": 43.4, "driver": 83.3}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
