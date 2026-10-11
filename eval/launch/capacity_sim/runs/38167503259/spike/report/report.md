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

Runner: 8 logical CPUs, 15.7 GiB, revision `c4b2f6ae40c5`, run `38167503259`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-100 | 100 | 27.0 [22.1, 31.9] | 123.0 [105.7, 144.4] | 353.2 [312.5, 668.5] | 737.0 [549.8, 873.6] | 64.8 [50.5, 93.0] | 1/152 | 0.0066 [0.0012, 0.0363] | 0 | 97 | 0% | 194.5 [173.0, 217.8] |
| burst-800 | 800 | 66.8 [58.3, 75.2] | 556.6 [548.4, 562.6] | 858.3 [830.4, 901.7] | 1158.9 [1087.5, 1231.4] | 547.0 [544.1, 553.0] | 9/1490 | 0.0060 [0.0032, 0.0114] | 210 | 200 | 51% | 172.6 [166.0, 179.7] |
| recovery-100 | 100 | 46.7 [32.9, 60.6] | 138.9 [129.6, 152.3] | 612.4 [557.0, 650.3] | 785.1 [734.8, 915.7] | 445.8 [408.8, 458.5] | 2/728 | 0.0027 [0.0008, 0.0100] | 210 | 200 | 0% | 158.8 [149.4, 168.4] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 13, "by_outcome": {"error:provider_unavailable": 13}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 78}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 37.9, "driver": 17.1}, "max_cpu_percent": {"provider": 50.0, "driver": 85.7}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
