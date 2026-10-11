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

## Scenario `faults`

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| healthy-150 | 150 | 42.8 [37.8, 47.8] | 123.8 [110.4, 141.6] | 518.4 [392.8, 593.1] | 786.6 [542.0, 884.5] | 43.1 [38.7, 56.9] | 1/216 | 0.0046 [0.0008, 0.0257] | 0 | 137 | 0% | 202.9 [183.6, 223.0] |
| busy-429-5pct | 150 | 42.1 [39.1, 45.1] | 126.1 [115.9, 140.2] | 608.6 [444.3, 721.9] | 1016.5 [942.4, 1269.6] | 74.6 [45.1, 205.9] | 5/424 | 0.0118 [0.0050, 0.0273] | 0 | 137 | 0% | 173.3 [161.7, 186.6] |
| outage | 150 | 25.3 [18.2, 32.5] | 905.3 [880.7, 925.5] | 1085.4 [1033.2, 1189.4] | 1306.1 [1086.4, 1310.5] | 876.0 [862.0, 889.3] | 1/96 | 0.0104 [0.0018, 0.0567] | 115 | 131 | 0% | 134.6 [117.7, 153.7] |
| recovered-150 | 150 | 15.3 [0.4, 30.2] | 160.7 [148.7, 183.2] | 761.3 [720.4, 804.3] | 1170.3 [804.3, 1376.0] | 638.9 [587.4, 664.5] | 0/254 | 0.0000 [0.0000, 0.0149] | 159 | 160 | 0% | 180.7 [163.7, 200.1] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 160, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 4, "by_outcome": {"error:provider_unavailable": 4}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 76}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 30.0, "driver": 18.1}, "max_cpu_percent": {"provider": 82.4, "driver": 95.8}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
