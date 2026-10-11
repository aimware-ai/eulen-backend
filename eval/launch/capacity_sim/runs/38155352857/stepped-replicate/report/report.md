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

## Scenario `stepped-replicate`

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 14.6 [10.6, 18.6] | 116.8 [100.6, 148.4] | 480.1 [325.9, 713.6] | 753.6 [518.7, 767.5] | 55.0 [45.8, 69.7] | 0/116 | 0.0000 [0.0000, 0.0321] | 0 | 55 | 0% | 197.9 [172.5, 226.9] |
| step-100 | 100 | 30.1 [25.5, 34.7] | 111.3 [104.2, 120.9] | 523.8 [330.6, 624.0] | 809.5 [624.0, 902.0] | 54.2 [36.5, 59.1] | 1/247 | 0.0040 [0.0007, 0.0226] | 0 | 100 | 0% | 186.5 [170.8, 204.4] |
| step-200 | 200 | 59.2 [54.3, 64.2] | 120.8 [111.9, 130.2] | 481.0 [390.3, 519.5] | 643.6 [576.7, 701.9] | 56.4 [49.5, 61.5] | 3/470 | 0.0064 [0.0022, 0.0186] | 0 | 182 | 0% | 161.4 [149.6, 173.9] |
| step-300 | 300 | 49.6 [29.5, 69.7] | 919.4 [872.8, 935.3] | 1253.6 [1185.9, 1317.1] | 1534.2 [1353.1, 1599.9] | 988.8 [971.8, 1003.6] | 22/453 | 0.0486 [0.0323, 0.0724] | 265 | 200 | 30% | 160.6 [148.3, 173.1] |
| step-400 | 400 | 27.9 [0.3, 55.5] | 267.8 [258.0, 282.6] | 618.5 [501.4, 765.6] | 982.0 [677.2, 1436.5] | 253.7 [230.4, 266.2] | 1/178 | 0.0056 [0.0010, 0.0311] | 409 | 200 | 25% | 159.0 [138.6, 181.8] |
| step-600 | 600 | 60.1 [47.4, 72.8] | 988.5 [977.0, 999.9] | 1165.8 [1133.6, 1185.2] | 1288.4 [1197.0, 1302.1] | 995.1 [988.0, 1001.3] | 3/417 | 0.0072 [0.0024, 0.0209] | 355 | 200 | 42% | 119.1 [111.8, 126.4] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | **no** | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 369}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 49, "by_outcome": {"error:provider_unavailable": 48, "abandoned": 1}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 680}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 38.0, "driver": 19.0}, "max_cpu_percent": {"provider": 99.7, "driver": 80.9}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
