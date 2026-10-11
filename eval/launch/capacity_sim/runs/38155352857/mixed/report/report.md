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

## Scenario `mixed`

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mixed-250 | 250 | 31.2 [11.4, 51.1] | 218.1 [207.3, 235.1] | 1190.7 [1165.8, 1240.2] | 1453.8 [1360.8, 1531.7] | 1052.7 [1042.0, 1058.9] | 3/1010 | 0.0030 [0.0010, 0.0087] | 282 | 200 | 38% | 178.9 [170.3, 188.3] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | **no** | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 58}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 8, "by_outcome": {"error:provider_unavailable": 7, "abandoned": 1}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | **no** | `{"reserved_after_drain": 5}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 227}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 45.2, "driver": 20.0}, "max_cpu_percent": {"provider": 100.6, "driver": 68.0}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
