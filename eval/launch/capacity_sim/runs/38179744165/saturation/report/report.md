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

Runner: 8 logical CPUs, 15.7 GiB, revision `dd0f093ab770`, run `38179744165`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| open-0.5 | 0.5 | 29.0 [25.3, 32.7] | 121.7 [104.7, 136.4] | 337.0 [287.4, 514.0] | 613.1 [398.4, 839.0] | 61.0 [41.8, 86.5] | 0/177 | 0.0000 [0.0000, 0.0212] | 0 | 114 | 0% | 193.7 [176.7, 214.2] |
| open-1.0 | 1 | 56.8 [48.7, 64.9] | 131.1 [117.9, 141.4] | 466.9 [357.9, 592.5] | 818.7 [690.5, 882.0] | 65.6 [57.6, 74.2] | 1/368 | 0.0027 [0.0005, 0.0152] | 43 | 199 | 0% | 206.2 [190.3, 223.5] |
| open-1.5 | 1.5 | 53.3 [48.5, 58.2] | 373.6 [361.0, 383.7] | 684.7 [638.1, 802.2] | 946.8 [845.2, 1011.6] | 352.0 [344.2, 362.1] | 4/520 | 0.0077 [0.0030, 0.0196] | 402 | 198 | 0% | 212.9 [200.9, 225.9] |
| open-2.5 | 2.5 | 59.9 [54.3, 65.5] | 882.4 [855.3, 910.5] | 1299.7 [1277.4, 1338.3] | 1566.7 [1470.6, 1618.9] | 1110.4 [1101.5, 1118.4] | 11/1434 | 0.0077 [0.0043, 0.0137] | 401 | 200 | 69% | 202.8 [196.2, 210.2] |
| arrivals-stopped | 0 | 51.6 [37.0, 66.1] | – | – | – | – | 0/0 | – | 401 | 200 | 16% | – |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 18, "by_outcome": {"error:provider_unavailable": 15, "abandoned": 3}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 715}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 35.1, "driver": 19.0}, "max_cpu_percent": {"provider": 52.0, "driver": 61.1}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
