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

## Scenario `stepped`

Runner: 8 logical CPUs, 15.7 GiB, revision `67f999e1f013`, run `38155352857`.

| phase | level | done/min | e2e p50 | e2e p95 | e2e p99 | first token p95 | failures | failure rate | waiting max | provider in-flight max | at limit | slot-s/turn |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| step-50 | 50 | 14.0 [10.9, 17.1] | 142.2 [114.3, 168.9] | 356.4 [303.8, 564.3] | 638.4 [370.0, 663.9] | 43.5 [32.0, 51.4] | 1/112 | 0.0089 [0.0016, 0.0488] | 0 | 57 | 0% | 197.6 [176.3, 222.1] |
| step-100 | 100 | 28.4 [24.0, 32.7] | 125.5 [108.3, 141.1] | 461.2 [384.0, 566.2] | 686.3 [526.7, 739.8] | 54.7 [37.0, 65.6] | 0/227 | 0.0000 [0.0000, 0.0166] | 0 | 97 | 0% | 205.0 [186.2, 223.6] |
| step-200 | 200 | 56.5 [51.8, 61.2] | 124.4 [115.2, 138.1] | 543.5 [436.3, 651.0] | 784.3 [675.4, 876.4] | 60.6 [53.6, 96.1] | 3/447 | 0.0067 [0.0023, 0.0195] | 0 | 184 | 0% | 175.3 [161.3, 189.4] |
| step-300 | 300 | 67.9 [63.4, 72.4] | 182.4 [170.9, 193.7] | 492.7 [433.9, 543.6] | 713.4 [581.2, 760.5] | 127.8 [115.2, 138.9] | 2/528 | 0.0038 [0.0010, 0.0137] | 77 | 200 | 77% | 163.4 [153.5, 174.6] |
| step-400 | 400 | 71.9 [65.8, 78.0] | 255.4 [249.3, 264.1] | 563.7 [532.7, 613.0] | 841.5 [735.0, 869.2] | 198.9 [193.1, 206.0] | 1/569 | 0.0018 [0.0003, 0.0099] | 170 | 200 | 66% | 163.4 [153.1, 174.7] |
| step-600 | 600 | 74.1 [67.0, 81.2] | 418.9 [406.1, 428.5] | 737.7 [690.2, 873.7] | 1037.5 [959.3, 1154.6] | 358.9 [353.6, 370.6] | 1/583 | 0.0017 [0.0003, 0.0097] | 210 | 200 | 74% | 166.5 [154.0, 177.9] |

| invariant | holds | evidence |
|---|---|---|
| I1_never_exceeds_provider_limit | yes | `{"peak_in_flight": 200, "limit": 200, "over_limit_429": 0}` |
| I2_no_hard_failure_under_saturation | **no** | `{"failures_outside_fault_phases": 19, "by_outcome": {"error:provider_unavailable": 19}, "sweeper_closures": 0}` |
| I3_queued_is_bare_and_before_tokens | yes | `{"turns_with_payload": 0, "turns_queued_after_token": 0}` |
| I4_no_hold_left_open | yes | `{"reserved_after_drain": 0}` |
| I5_within_platform_request_limit | **no** | `{"turns_over_limit": 59}` |
| V1_harness_not_the_bottleneck | yes | `{"p95_cpu_percent": {"provider": 33.9, "driver": 18.0}, "max_cpu_percent": {"provider": 51.9, "driver": 63.9}}` |
| V2_no_egress | yes | `{"probes": {"1.1.1.1:443": "refused:ConnectionRefusedError", "api.deepinfra.com:443": "refused:ConnectionRefusedError"}}` |
| V3_no_entitlement_refusals | yes | `{"count": 0}` |
| V4_no_process_died | yes | `{"exited": []}` |
