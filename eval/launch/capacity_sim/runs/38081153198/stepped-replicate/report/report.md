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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 13.2 [11.5, 15.0] | 141.0 [116.2, 179.1] | 474.3 [322.6, 536.3] | 602.5 [474.3, 639.8] | 61.6 [45.8, 72.4] | 1/102 | 0.0098 [0.0017, 0.0535] | 0 | 55 | 0% | 191.1 [167.4, 216.0] |
| step-100 | 100 | 28.9 [25.4, 32.4] | 126.9 [116.7, 147.0] | 495.7 [386.6, 593.3] | 797.6 [580.7, 889.5] | 58.8 [48.1, 70.1] | 3/234 | 0.0128 [0.0044, 0.0370] | 0 | 98 | 0% | 153.3 [139.7, 169.5] |
| step-200 | 200 | 40.5 [31.8, 49.2] | 186.8 [168.4, 214.6] | 643.0 [469.3, 733.1] | 860.7 [744.3, 886.7] | 65.5 [59.0, 80.0] | 12/329 | 0.0365 [0.0210, 0.0627] | 0 | 152 | 0% | 146.7 [133.4, 161.2] |
| step-300 | 300 | 43.6 [36.0, 51.3] | 283.3 [262.9, 304.5] | 626.9 [570.4, 693.5] | 861.7 [775.0, 877.5] | 151.7 [135.4, 159.0] | 8/362 | 0.0221 [0.0112, 0.0430] | 69 | 152 | 0% | 140.7 [128.6, 152.4] |
| step-400 | 400 | 44.4 [40.0, 48.8] | 370.5 [354.0, 391.0] | 690.1 [655.7, 712.5] | 755.8 [718.6, 768.9] | 254.5 [249.4, 260.2] | 21/369 | 0.0569 [0.0375, 0.0854] | 159 | 146 | 0% | 99.3 [89.0, 110.5] |
| step-600 | 600 | 43.4 [35.9, 50.9] | 615.9 [591.6, 637.2] | 900.9 [860.6, 923.8] | 1007.2 [925.7, 1012.3] | 490.4 [480.7, 501.8] | 0/333 | 0.0000 [0.0000, 0.0114] | 209 | 149 | 0% | 38.4 [26.8, 52.6] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 192, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 90, "by_outcome": {"abandoned": 90}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 132}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 30.5, "driver": 44.7}, "max_cpu_percent": {"provider": 55.0, "driver": 85.7}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
