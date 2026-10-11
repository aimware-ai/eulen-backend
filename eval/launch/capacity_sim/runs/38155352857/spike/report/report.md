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

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-100 | 100 | 27.5 [22.4, 32.6] | 138.2 [112.8, 156.4] | 427.7 [374.9, 484.9] | 631.0 [450.8, 762.4] | 57.2 [39.8, 92.4] | 1/178 | 0.0056 [0.0010, 0.0311] | 0 | 99 | 0% | 192.8 [173.7, 214.9] |
| burst-800 | 800 | 67.8 [57.7, 77.8] | 549.7 [544.9, 555.1] | 853.2 [827.3, 886.7] | 1129.6 [1052.3, 1190.3] | 534.5 [532.3, 536.3] | 2/1486 | 0.0014 [0.0004, 0.0049] | 210 | 200 | 61% | 177.3 [170.3, 184.7] |
| recovery-100 | 100 | 45.5 [30.5, 60.5] | 155.1 [142.4, 169.6] | 569.5 [550.5, 605.9] | 734.0 [698.0, 761.2] | 432.8 [409.7, 439.5] | 3/693 | 0.0043 [0.0015, 0.0126] | 210 | 200 | 23% | 166.0 [157.3, 175.0] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 7, "by_outcome": {"error:provider_unavailable": 7}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 64}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 33.9, "driver": 18.0}, "max_cpu_percent": {"provider": 45.0, "driver": 65.7}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
