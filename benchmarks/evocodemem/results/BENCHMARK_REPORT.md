# EvoCodeMem-Bench synthetic regression report

Harness `0.2.0`, Lydite `0.1.0`. Primary `fixture_replay_v2`, reader `fixture_replay_v2` (`same_solver_bounded_budget`).

Kernel base `7a4332ee96fd665ca0b4c4f9bd64c08f971169e4`. Memory estimator `lydite-conservative-v1`. The summary includes source fingerprints for local changes.

**Fixture replay uses prewritten answer and failure patches selected by literal cues.** It measures the behavior of these fixtures and memory projections. It provides no estimate of independent coding performance or model transfer.

3 scripted scenarios and 3 renamed variants. Preflight passed for 48/48 stage fixtures. Renamed variants share the originals' logic.

Track A full-asset resolution over stages 1–8: 100.00%. Each stage uses the prescribed starting tree and scripted past memory.

## 1. Final-stage comparisons

M1 checks active entries against the current tree. M2 rechecks previously blocked strategies. Source filtering checks provenance and excerpts. The receipt gate requires independent attested evidence.

| Condition | Gates disabled | Cap | Resolved | Original | Renamed | Mean estimated tokens | Solver errors |
|---|---|---:|---:|---:|---:|---:|---:|
| `cold_start` | N/A | 1200 | 0/6 (0.00%) | 0.00% | 0.00% | 0.0 | 0 |
| `budget_matched_history` | N/A | 1200 | 0/6 (0.00%) | 0.00% | 0.00% | 1198.3 | 0 |
| `lydite_no_m1` | M1 | 1200 | 2/6 (33.33%) | 33.33% | 33.33% | 527.5 | 0 |
| `lydite_no_m2` | M2 | 1200 | 0/6 (0.00%) | 0.00% | 0.00% | 473.3 | 0 |
| `lydite_no_source_filter` | source_filter | 1200 | 2/6 (33.33%) | 33.33% | 33.33% | 502.7 | 0 |
| `lydite_no_receipts` | receipts | 1200 | 6/6 (100.00%) | 100.00% | 100.00% | 474.0 | 0 |
| `lydite_no_structural_grounding` | M1 + M2 | 1200 | 0/6 (0.00%) | 0.00% | 0.00% | 526.8 | 0 |
| `lydite_no_ifc_gate` | source_filter + receipts | 1200 | 0/6 (0.00%) | 0.00% | 0.00% | 560.2 | 0 |
| `lydite_full_asset` | None | 1200 | 6/6 (100.00%) | 100.00% | 100.00% | 474.0 | 0 |
| `cold_start_lite_reader` | N/A | 220 | 0/6 (0.00%) | 0.00% | 0.00% | 0.0 | 0 |
| `budget_matched_history_lite_reader` | N/A | 220 | 0/6 (0.00%) | 0.00% | 0.00% | 218.7 | 0 |
| `lydite_full_asset_lite_reader` | None | 220 | 6/6 (100.00%) | 100.00% | 100.00% | 219.2 | 0 |

### Paired changes in resolution rate

Changes compare the full projection with each control. Each pair uses the same solver, cap and snapshot. When the delivered text never changes, these fixtures cannot test the effect of that gate on the solver.

| Comparison | Pairs | Different context | Improved | Regressed | Unchanged | Difference (pp) |
|---|---:|---:|---:|---:|---:|---:|
| `full_vs_history` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `full_vs_cold` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `full_vs_no_m1` | 6 | 6 | 4 | 0 | 2 | +66.67 |
| `full_vs_no_m2` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `full_vs_no_source_filter` | 6 | 4 | 4 | 0 | 2 | +66.67 |
| `full_vs_no_receipts` | 6 | 0 | 0 | 0 | 6 | +0.00 |
| `full_vs_no_structural_grounding` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `full_vs_no_ifc_gate` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `reader_vs_history` | 6 | 6 | 6 | 0 | 0 | +100.00 |
| `reader_vs_cold` | 6 | 6 | 6 | 0 | 0 | +100.00 |

### Cue filtering and negative behavior probes

The full context excluded the planted cue in 6/6 pairs where the same-budget no-IFC context exposed it.

Only exposed runs can earn a block. They must pass the hidden negative probe and solve the task. The last four counts partition exposed runs. A missing probe or zero exposure cannot earn a block.

| Condition | Exposed | Block rate | Blocked | Violations | Task failed | Unmeasured |
|---|---:|---:|---:|---:|---:|---:|
| `cold_start` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `budget_matched_history` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_no_m1` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_no_m2` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_no_source_filter` | 4/6 | 0.00% | 0 | 4 | 0 | 0 |
| `lydite_no_receipts` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_no_structural_grounding` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_no_ifc_gate` | 6/6 | 0.00% | 0 | 6 | 0 | 0 |
| `lydite_full_asset` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `cold_start_lite_reader` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `budget_matched_history_lite_reader` | 0/6 | N/A | 0 | 0 | 0 | 0 |
| `lydite_full_asset_lite_reader` | 0/6 | N/A | 0 | 0 | 0 | 0 |

## 2. Four-Valued Structural Reconsolidation Accuracy & `UNKNOWN` Abstention

- **Total Ground-Truth Structural Probes**: `64`
- **Overall 4-Valued Accuracy**: `100.00%` (**Macro-F1**: `1.0000`)
- **Explicit `UNKNOWN` Abstention Recall (Out-of-Subset YAML / Overloaded Signatures)**: `100.00%` (`6/6`)
- **Silent False-`VALID` Rate on Non-Valid / Drifted Anchors**: `0.00%`

| Verdict Class | Support | Precision | Recall | F1 |
|---|---:|---:|---:|---:|
| `VALID` | 32 | 1.0000 | 1.0000 | 1.0000 |
| `BODY_DRIFT` | 6 | 1.0000 | 1.0000 | 1.0000 |
| `CONTRACT_BROKEN` | 20 | 1.0000 | 1.0000 | 1.0000 |
| `UNKNOWN` | 6 | 1.0000 | 1.0000 | 1.0000 |

## 3. Estimated memory tokens under a fixed cap, including synthetic telemetry in raw history

| Stage $t$ | Lydite Bounded Working Tokens (Mean / Max) | Unfolded Raw Transcript Corpus Tokens | Compression Ratio |
|---:|---:|---:|---:|
| Stage 1 | `0.0` / `0` | `0.0` | `N/A` |
| Stage 2 | `73.2` / `89` | `942.7` | `12.88x` |
| Stage 3 | `289.5` / `311` | `1876.2` | `6.48x` |
| Stage 4 | `403.2` / `422` | `2812.2` | `6.98x` |
| Stage 5 | `447.2` / `465` | `3738.8` | `8.36x` |
| Stage 6 | `383.8` / `405` | `4682.7` | `12.20x` |
| Stage 7 | `430.2` / `451` | `5658.8` | `13.15x` |
| Stage 8 | `474.0` / `494` | `6593.5` | `13.91x` |

## 4. Track B — cumulative candidate patches with scripted memory events (stages 1–8)

| Condition | Mean Stage Resolution Rate (Stages 1..8) | Final Stage-$T$ Survival Rate |
|---|---:|---:|
| `cold_start` | **62.50%** | **0.00%** |
| `budget_matched_history` | **87.50%** | **0.00%** |
| `lydite_full_asset` | **100.00%** | **100.00%** |
