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

Runner: 8 logical CPUs, 15.7 GiB, revision `dd0f093ab770`, run `38179744165`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 12.6 [9.4, 15.8] | 144.6 [119.8, 171.9] | 438.6 [336.8, 601.6] | 680.0 [444.8, 702.6] | 51.0 [35.1, 69.0] | 1/101 | 0.0099 [0.0018, 0.0540] | 0 | 53 | 0% | 205.8 [183.5, 231.3] |
| step-100 | 100 | 28.4 [26.3, 30.4] | 117.2 [106.6, 137.8] | 424.3 [354.2, 569.2] | 738.3 [501.6, 784.8] | 64.3 [45.9, 83.7] | 1/226 | 0.0044 [0.0008, 0.0246] | 0 | 106 | 0% | 191.8 [173.8, 212.8] |
| step-200 | 200 | 53.1 [48.1, 58.2] | 131.4 [124.3, 139.6] | 443.2 [395.7, 546.5] | 736.8 [614.8, 841.4] | 55.9 [50.1, 68.7] | 2/426 | 0.0047 [0.0013, 0.0169] | 6 | 200 | 12% | 205.0 [191.4, 220.0] |
| step-300 | 300 | 54.4 [50.0, 58.8] | 238.0 [228.3, 250.0] | 588.6 [526.6, 649.2] | 800.6 [713.0, 948.1] | 177.9 [172.2, 187.9] | 4/446 | 0.0090 [0.0035, 0.0228] | 184 | 199 | 0% | 199.5 [187.1, 213.5] |
| step-400 | 400 | 59.1 [52.0, 66.3] | 313.6 [301.9, 323.2] | 664.9 [568.7, 721.2] | 907.0 [788.5, 963.2] | 263.3 [258.7, 269.0] | 3/478 | 0.0063 [0.0021, 0.0183] | 356 | 200 | 47% | 188.6 [176.0, 201.6] |
| step-600 | 600 | 56.9 [50.8, 63.0] | 547.2 [536.8, 554.3] | 844.0 [799.7, 899.0] | 1032.7 [959.4, 1093.4] | 486.5 [479.0, 502.6] | 1/451 | 0.0022 [0.0004, 0.0124] | 401 | 199 | 0% | 197.3 [185.4, 210.1] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 23, "by_outcome": {"error:provider_unavailable": 23}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 73}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 36.8, "driver": 17.9}, "max_cpu_percent": {"provider": 59.4, "driver": 88.6}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
