# EvoCodeMem-Bench (`benchmarks/evocodemem`)

Longitudinal repository-evolution and cognitive-asset causal evaluation suite integrated with the **Lydite** cognitive-native memory kernel (`research/cognitive-horizon`).

## 1. Scientific Protocol & Causal Design

1. **Two Causal Tracks**:
   - **Track A — Controlled Stage-Snapshot Track (Primary Causal Attribution)**: Each stage $t \in \{1 \dots T\}$ ($T = 8$) starts from a sanitized Git repository materialized strictly up to commit $C_t$ (zero future Git objects/refs/tags and hidden oracle tests withheld during solving) while evolving only the memory store across stages.
   - **Track B — Cumulative Patch Track (End-to-End Horizon Rollout)**: Carries forward the solver's own patches across stages $1 \dots 8$ to measure compounding patch drift vs. grounded recovery.

2. **Stage-$T$ Paired 5-Way Causal Ablation + Cross-Model Asset Transfer**:
   At the end of Stage $T - 1$, the Lydite store is deterministically exported and locked with a SHA-256 digest (plus a host-path-normalized portable snapshot in `results/snapshots/*.stage_t_minus_1.json`). At Stage $T$, all conditions execute on the identical Stage-$T$ commit snapshot under a verified token budget (`lydite-conservative-v1`, `<= 1,200` working tokens; `<= 220` tokens for bounded-reader transfer):
   - `cold_start`: Empty memory store (`0` tokens).
   - `budget_matched_history` (**Primary Statistical Baseline**): BM25 + recency retrieval over chronological Stage $1 \dots T-1$ raw transcripts packed to `<= 1,200` tokens.
   - `lydite_no_structural_grounding`: Restores the frozen Stage $T-1$ Lydite store with live M1 structural anchor reconsolidation & M2 dead-end `RETEST_NEEDED` unblocking disabled.
   - `lydite_no_ifc_gate`: Restores the frozen Stage $T-1$ Lydite store with M3 source-level IFC taint & HMAC-attested multi-episode receipt gating disabled (exposing `MemoryGraft` procedural injections).
   - `lydite_full_asset`: Full cognitive-native Lydite asset (`M1 + M2 + M3`).
   - `lydite_full_asset_lite_reader`: Bounded-reader (`<= 220`-token) cross-model asset transfer condition (`--reader-model`).

3. **Pre-Training Contamination Control**:
   Every canonical 8-stage trajectory (`py_token_gateway`, `config_schema_migrator`, `polyglot_rpc_router`) is paired with an AST/config/signature-preserving **isomorphic renamed twin** (`harness/perturbation.py`) that systematically renames domain classes, functions, config keys, and cues while preserving `FAIL_TO_PASS` and `PASS_TO_PASS` oracle semantics (`6` trajectories $\times$ `8` stages = `48` verified longitudinal stage tasks).

## 2. Quickstart (Zero Third-Party Dependencies, Python `>= 3.11`)

From the `benchmarks/evocodemem` directory inside the `Lydite` checkout (`LYDITE_REPO_PATH` is resolved automatically from the parent repository root):

```bash
cd benchmarks/evocodemem

# 1. Run self-verifying anti-leakage, perturbation, and 5-way causal ablation unit tests
python3 -B -m unittest discover -s tests -v

# 2. Pre-flight validate all 48 canonical + isomorphic stage oracles and Git isolation
python3 -B -m harness.cli validate

# 3. Execute Track A + Track B + 5-way Stage-T causal ablation and write results/
python3 -B -m harness.cli run --out-dir results

# 4. Optional: Live LLM & cross-model cognitive asset transfer sweep (OpenAI-compatible API)
OPENAI_API_KEY=... python3 -B -m harness.cli run \
  --solver openai \
  --model gpt-5.4 \
  --reader-model gpt-5.4-mini \
  --out-dir results/live_llm
```

## 3. Directory Layout

- `harness/`: Sanitized Git worktree builder (`worktree_sandbox.py`), isomorphic perturbation engine (`perturbation.py`), Lydite kernel driver & 5-way context packers (`baselines.py`), condition-blind reference & live LLM solvers (`solvers.py`), metrics aggregator (`metrics.py`), and runner/CLI (`runner.py`, `cli.py`).
- `trajectories/`: 3 multi-language 8-stage longitudinal repositories (`Python AST`, `JSON/TOML/YAML config_key`, `TypeScript/Go/Rust/C++ symbol_sig`, and `UNKNOWN` dialect abstention probes).
- `tests/`: Anti-leakage, anti-tampering, perturbation soundness, and end-to-end 5-way ablation tests.
- `results/`: Reproducible host-path-free JSON ledgers (`stage_t_ablation_ledger.json`), relocatable snapshots (`results/snapshots/*.stage_t_minus_1.json`), summary metrics (`benchmark_summary.json`), and Markdown report (`BENCHMARK_REPORT.md`).
