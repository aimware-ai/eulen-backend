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

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mixed-250 | 250 | 46.0 [42.3, 49.7] | 211.9 [205.1, 220.6] | 598.7 [556.0, 657.7] | 802.7 [772.7, 843.6] | 115.2 [110.5, 123.3] | 16/1484 | 0.0108 [0.0066, 0.0174] | 70 | 182 | 0% | 167.3 [160.5, 174.0] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 28, "by_outcome": {"abandoned": 28}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 28}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 48.1, "driver": 46.3}, "max_cpu_percent": {"provider": 99.1, "driver": 90.1}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |

## Scenario `soak`

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| soak-200 | 200 | 44.8 [42.9, 46.6] | 162.3 [158.7, 166.9] | 559.1 [534.0, 585.2] | 776.4 [755.5, 793.1] | 57.2 [54.7, 61.2] | 49/5434 | 0.0090 [0.0068, 0.0119] | 0 | 169 | 0% | 178.0 [174.5, 181.4] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 50, "by_outcome": {"abandoned": 50}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 51}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 31.6, "driver": 45.9}, "max_cpu_percent": {"provider": 54.2, "driver": 89.1}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |

## Scenario `spike`

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-100 | 100 | 24.5 [21.6, 27.4] | 144.8 [122.1, 165.9] | 549.0 [447.3, 650.7] | 849.6 [562.9, 871.7] | 64.7 [46.1, 99.7] | 4/157 | 0.0255 [0.0100, 0.0637] | 0 | 97 | 0% | 191.6 [174.6, 211.6] |
| burst-800 | 800 | 37.8 [31.2, 44.3] | 880.5 [864.1, 896.1] | 1219.3 [1197.4, 1240.5] | 1364.5 [1335.2, 1402.0] | 881.5 [872.5, 891.7] | 92/1150 | 0.0800 [0.0657, 0.0971] | 210 | 200 | 3% | 151.4 [145.8, 157.2] |
| recovery-100 | 100 | 37.2 [31.1, 43.3] | 149.8 [137.6, 170.3] | 847.2 [677.4, 892.4] | 1044.9 [926.4, 1126.6] | 597.5 [411.2, 724.0] | 3/519 | 0.0058 [0.0020, 0.0169] | 210 | 152 | 0% | 166.4 [155.2, 177.6] |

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

## Scenario `stepped`

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 12.1 [10.4, 13.9] | 126.9 [111.1, 149.0] | 520.3 [354.6, 718.2] | 727.4 [526.5, 774.8] | 54.1 [39.8, 93.6] | 3/97 | 0.0309 [0.0106, 0.0870] | 0 | 53 | 0% | 202.8 [170.6, 239.6] |
| step-100 | 100 | 28.4 [23.0, 33.7] | 134.2 [120.5, 144.6] | 423.4 [360.6, 658.4] | 817.9 [583.2, 897.9] | 54.8 [40.4, 71.5] | 4/219 | 0.0183 [0.0071, 0.0460] | 0 | 98 | 0% | 194.9 [179.5, 212.2] |
| step-200 | 200 | 38.0 [33.1, 42.9] | 207.3 [186.9, 248.2] | 562.8 [490.2, 719.5] | 824.3 [729.6, 883.4] | 59.2 [43.5, 99.9] | 5/317 | 0.0158 [0.0068, 0.0364] | 0 | 134 | 0% | 167.6 [155.7, 181.2] |
| step-300 | 300 | 47.0 [39.4, 54.6] | 269.4 [248.8, 286.6] | 697.5 [580.7, 754.3] | 849.7 [783.3, 898.6] | 163.3 [149.3, 177.8] | 19/380 | 0.0500 [0.0322, 0.0768] | 66 | 159 | 0% | 157.3 [145.9, 170.5] |
| step-400 | 400 | 49.1 [41.3, 56.9] | 365.2 [342.9, 386.7] | 632.5 [592.6, 654.0] | 728.3 [671.2, 848.1] | 263.5 [254.6, 276.3] | 26/399 | 0.0652 [0.0449, 0.0938] | 164 | 166 | 0% | 143.3 [133.1, 153.2] |
| step-600 | 600 | 43.2 [37.6, 48.9] | 649.1 [633.8, 666.3] | 956.3 [890.9, 978.7] | 1023.9 [981.7, 1046.9] | 514.6 [509.9, 519.5] | 0/349 | 0.0000 [0.0000, 0.0109] | 208 | 157 | 0% | 152.6 [141.0, 165.6] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 190, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 97, "by_outcome": {"abandoned": 97}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 140}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 27.3, "driver": 44.2}, "max_cpu_percent": {"provider": 39.1, "driver": 88.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |

## Scenario `stepped-replicate`

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 13.2 [11.5, 15.0] | 141.0 [116.2, 179.1] | 474.3 [322.6, 536.3] | 602.5 [474.3, 639.8] | 61.6 [45.8, 72.4] | 1/102 | 0.0098 [0.0017, 0.0535] | 0 | 55 | 0% | 207.2 [181.1, 235.6] |
| step-100 | 100 | 28.9 [25.4, 32.4] | 126.9 [116.7, 147.0] | 495.7 [386.6, 593.3] | 797.6 [580.7, 889.5] | 58.8 [48.1, 70.1] | 3/234 | 0.0128 [0.0044, 0.0370] | 0 | 98 | 0% | 194.1 [178.0, 212.2] |
| step-200 | 200 | 40.5 [31.8, 49.2] | 186.8 [168.4, 214.6] | 643.0 [469.3, 733.1] | 860.7 [744.3, 886.7] | 65.5 [59.0, 80.0] | 12/329 | 0.0365 [0.0210, 0.0627] | 0 | 152 | 0% | 162.1 [149.9, 176.5] |
| step-300 | 300 | 43.6 [36.0, 51.3] | 283.3 [262.9, 304.5] | 626.9 [570.4, 693.5] | 861.7 [775.0, 877.5] | 151.7 [135.4, 159.0] | 8/362 | 0.0221 [0.0112, 0.0430] | 69 | 152 | 0% | 155.5 [144.3, 167.6] |
| step-400 | 400 | 44.4 [40.0, 48.8] | 370.5 [354.0, 391.0] | 690.1 [655.7, 712.5] | 755.8 [718.6, 768.9] | 254.5 [249.4, 260.2] | 21/369 | 0.0569 [0.0375, 0.0854] | 159 | 146 | 0% | 135.7 [126.0, 145.1] |
| step-600 | 600 | 43.4 [35.9, 50.9] | 615.9 [591.6, 637.2] | 900.9 [860.6, 923.8] | 1007.2 [925.7, 1012.3] | 490.4 [480.7, 501.8] | 0/333 | 0.0000 [0.0000, 0.0114] | 209 | 149 | 0% | 156.0 [144.4, 167.8] |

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

## Scenario `sustained`

Runner: 8 logical CPUs, 15.7 GiB, revision `810d74299a7c`, run `38081153198`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| sustained-250 | 250 | 62.8 [57.9, 67.7] | 146.1 [141.4, 150.2] | 500.7 [474.2, 537.4] | 748.1 [692.1, 808.0] | 71.6 [68.1, 74.8] | 10/2627 | 0.0038 [0.0021, 0.0070] | 30 | 200 | 0% | 169.5 [164.3, 174.3] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 14, "by_outcome": {"abandoned": 14}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 14}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 27.0, "driver": 46.7}, "max_cpu_percent": {"provider": 36.0, "driver": 93.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
