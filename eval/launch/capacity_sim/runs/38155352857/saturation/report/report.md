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

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| open-0.5 | 0.5 | 28.0 [23.3, 32.7] | 120.0 [107.5, 135.6] | 512.0 [404.4, 602.9] | 637.2 [580.6, 703.2] | 52.1 [43.2, 84.2] | 0/177 | 0.0000 [0.0000, 0.0212] | 0 | 99 | 0% | 213.5 [193.0, 237.1] |
| open-1.0 | 1 | 57.8 [52.4, 63.3] | 132.8 [119.8, 144.5] | 598.6 [469.7, 692.0] | 776.6 [706.1, 866.8] | 52.7 [43.7, 58.3] | 4/361 | 0.0111 [0.0043, 0.0281] | 0 | 189 | 0% | 185.3 [168.4, 203.2] |
| open-1.5 | 1.5 | 39.7 [25.5, 53.8] | 961.7 [952.9, 971.3] | 1354.9 [1244.8, 1415.0] | 1561.0 [1452.9, 1609.2] | 939.5 [922.9, 952.8] | 10/522 | 0.0192 [0.0104, 0.0349] | 373 | 200 | 24% | 178.0 [165.2, 190.6] |
| open-2.5 | 2.5 | 4.7 [0.3, 9.1] | 1322.2 [1303.6, 1343.4] | 1673.7 [1655.2, 1689.1] | 1762.9 [1751.9, 1774.5] | 1489.3 [1481.2, 1496.6] | 50/1430 | 0.0350 [0.0266, 0.0458] | 409 | 200 | 6% | 154.5 [148.4, 161.0] |
| arrivals-stopped | 0 | 67.4 [64.8, 69.9] | – | – | – | – | 0/0 | – | 210 | 200 | 47% | – |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | **no** | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 103}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 68, "by_outcome": {"error:provider_unavailable": 20, "abandoned": 48}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 1806}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 39.1, "driver": 19.1}, "max_cpu_percent": {"provider": 60.1, "driver": 53.0}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
