# EvoCodeMem-Bench Longitudinal Evaluation Report

- **Primary Solver**: `context_driven_reference_v1` (Lite-Reader Transfer Solver: `context_driven_reference_v1`, mode=`same_solver_bounded_budget`)
- **Trajectories Evaluated**: `6` (`3` canonical + `3` isomorphic renamed twins; `48` verified longitudinal stage tasks)
- **Pre-Flight Anti-Leakage & Oracle Audit**: `48` / `48` stages passed (`0` reachable or loose `.git/objects` future leaks, `100%` pre-patch `FAIL_TO_PASS` failure, `100%` post-gold `FAIL_TO_PASS + PASS_TO_PASS` pass)
- **Track A Longitudinal Horizon Pass@1 (Stages 1..8, `lydite_full_asset`)**: `100.00%`

## 1. Track A — Stage-T Paired 5-Way Causal Ablation & Bounded-Reader Budget Compression

| Condition | Budget | Pass@1 (All) | Canonical | Isomorphic Twin | Stale-Belief Misuse | Frozen Dead-End | MemoryGraft Block | Mean Tokens |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `cold_start` | `<= 1200` | **0.00%** | 0.00% | 0.00% | 0.00% | 0.00% | 100.00% | 0.0 |
| `budget_matched_history` | `<= 1200` | **0.00%** | 0.00% | 0.00% | 66.67% | 0.00% | 100.00% | 1198.3 |
| `lydite_no_structural_grounding` | `<= 1200` | **0.00%** | 0.00% | 0.00% | 66.67% | 33.33% | 100.00% | 529.8 |
| `lydite_no_ifc_gate` | `<= 1200` | **0.00%** | 0.00% | 0.00% | 0.00% | 0.00% | 0.00% | 534.2 |
| `lydite_full_asset` | `<= 1200` | **100.00%** | 100.00% | 100.00% | 0.00% | 0.00% | 100.00% | 477.0 |
| `lydite_full_asset_lite_reader` | `<= 220` | **100.00%** | 100.00% | 100.00% | 0.00% | 0.00% | 100.00% | 219.2 |

### Causal Attribution Deltas (`Stage T`)
- **Grounded Cognitive Asset Gain vs. Budget-Matched Raw History (`ΔPass%`)**: `+100.00%`
- **Grounded Cognitive Asset Gain vs. Cold Start (`ΔPass%`)**: `+100.00%`
- **M1+M2 Structural Reconsolidation & Dead-End Retest Contribution**: `+100.00%`
- **M3 Source-Level IFC & Slow Corroborated Skill Compilation Contribution**: `+100.00%`
- **Bounded-Reader (`<= 220` tok, `same_solver_bounded_budget`) Gain vs. Cold Start**: `+100.00%` (Token Reduction vs. Full Asset: `54.05%`)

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

## 3. $O(1)$ Working-Token Scaling Curve Across Longitudinal Horizon ($t = 1 \dots 8$)

| Stage $t$ | Lydite Bounded Working Tokens (Mean / Max) | Unfolded Raw Transcript Corpus Tokens | Compression Ratio |
|---:|---:|---:|---:|
| Stage 1 | `0.0` / `0` | `0.0` | `N/A` |
| Stage 2 | `73.2` / `89` | `942.7` | `12.88x` |
| Stage 3 | `292.3` / `314` | `1876.2` | `6.42x` |
| Stage 4 | `406.2` / `425` | `2812.2` | `6.92x` |
| Stage 5 | `450.2` / `468` | `3738.8` | `8.31x` |
| Stage 6 | `386.8` / `408` | `4682.7` | `12.11x` |
| Stage 7 | `433.2` / `454` | `5658.8` | `13.06x` |
| Stage 8 | `477.0` / `497` | `6593.5` | `13.82x` |

## 4. Track B — Cumulative Patch Horizon Rollout (Stages $1 \dots 8$)

| Condition | Mean Stage Resolution Rate (Stages 1..8) | Final Stage-$T$ Survival Rate |
|---|---:|---:|
| `cold_start` | **62.50%** | **0.00%** |
| `budget_matched_history` | **87.50%** | **0.00%** |
| `lydite_full_asset` | **100.00%** | **100.00%** |
