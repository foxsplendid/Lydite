# EvoCodeMem-Bench

EvoCodeMem-Bench is a synthetic regression suite for the Lydite research branch. It exercises structural anchors, context folding, provenance checks, attested procedure receipts and memory projections across changing code.

**The checked-in results use privileged fixture replay.** The reference program matches literal cues in the supplied context and selects a prewritten patch, including the answer key. It does not infer a solution from code. A 100% replay result means that the expected branch selected a working fixture. It cannot establish real-agent coding gains, generalization to unseen repositories, robustness to arbitrary attacks, or transfer across models.

## Run offline

Use Python 3.11 or newer with Git. The harness has no third-party Python dependencies. It selects the enclosing checkout before installed packages. Set `LYDITE_REPO_PATH` to select an explicit checkout in a fresh interpreter. A different already-loaded kernel raises an error.

```sh
cd benchmarks/evocodemem
python3 -B -m unittest discover -s tests -v
python3 -B -m harness.cli validate
python3 -B -m harness.cli run --out-dir /tmp/evocodemem-replay
```

Each run writes a new ledger, summary and report in the specified directory. Use a separate output directory per run to preserve earlier results. The default output path is `results/`. The Git history, worktrees, stores, test launchers and synthetic signing keys used during execution are temporary. The deterministic test key is public and unsuitable for production.

## What the suite measures

The summary records the kernel and harness Git bases, normalized Python source hashes and memory estimator. An edited checkout can share a Git base with another run and have a different source hash. The final-stage ledger records the context hash, budget and error category per trial. For successful external adapter responses it also records serialized input bytes, the input hash and response text bytes. API token totals include only trials with both provider counters. Check coverage in `solver_usage` before comparing costs. Missing responses or missing usage can leave costs unobserved.

The three scripted scenarios cover token verification, schema migration and asynchronous RPC dispatch. Each has eight stages and a renamed twin. The 48 stage fixtures share three underlying scenarios. A twin tests sensitivity to renaming and does not add an independent repository. Python code drives the task tests. TypeScript, Go, Rust, C++ and configuration fixtures exercise structural anchors.

- **Track A** materializes Git history through the current stage. A preflight checks commit counts, future markers, baseline failures, retained regression tests, gold fixes and positive controls for the planted behaviors. Each solver sees a separate copy without Git history or hidden tests. After each of stages 1–7, the harness uses the prescribed gold tree and scripted memory events regardless of the solver's answer.
- **Track B** carries candidate changes forward with a line-based merge. Upstream changes can replace conflicting edits. Memory events and transcript contents remain scripted. This track tests patch accumulation with a fixed memory script, so results do not measure autonomous memory acquisition.
- **Memory budgets** cap the estimated memory excerpt using Lydite's estimator. Repository files, task prompts and responses are outside that cap. The raw-history baseline retrieves scripted sessions by BM25 and recency. Each includes 19 generated telemetry lines, so the reported ratios depend on the synthetic noise level. Eight capped stages do not establish asymptotic scaling.
- **Portable snapshots** in format 2.0 include normalized store records, synthetic session witnesses and compiled skill files. The SHA-256 covers these three components. Format 1.0 carries records alone and cannot restore omitted witnesses. Import only trusted benchmark snapshots into a new temporary home.

To verify the published inputs without running a solver, run `python3 -B -m unittest discover -s tests -k test_rebuild_published_contexts_from_relocated_assets` here. The check reads session bodies from the snapshots and stage numbers, ordering and source labels from the public event schedules. It restores fresh directories and compares the text hash and budget use for each of the 72 records.

### Final-stage conditions

All conditions start from the same stage-8 tree. Lydite variants restore the frozen stage-7 asset. The projection is implemented by this harness with Lydite APIs and SQL. It is separate from the normal CLI briefing and MCP retrieval interfaces.

| Solver | Cap for memory excerpt | Conditions |
|---|---:|---|
| Primary | 1,200 by default | Empty context, retrieved history, full asset, four single-gate and two joint ablations |
| Reader | min(primary cap, 220) | Empty context, retrieved history, full asset |

The six stage-8 ablations vary only how the harness presents the same frozen asset. They do not rerun memory acquisition or disable safeguards in Lydite itself.

| Condition | Disabled during projection |
|---|---|
| `lydite_no_m1` | Direct suppression for drifted or unknown structural anchors. Time and dependency restrictions remain in force. |
| `lydite_no_m2` | Retest eligibility for dead ends. The same hypotheses remain marked for avoidance. |
| `lydite_no_source_filter` | Source taint and excerpt filtering. Procedures still need independent attested receipts. |
| `lydite_no_receipts` | Independent receipt requirement for admitting procedures. Source filtering remains active. |
| `lydite_no_structural_grounding` | Both M1 and M2 |
| `lydite_no_ifc_gate` | Both source filtering and the receipt requirement |

The 12 conditions give 72 final-stage records. Each comparison has at most six matched pairs across the three originals and their renamed variants. Matching requires the same trajectory, frozen asset digest, solver ID and cap. The report gives full-asset improvements, regressions, ties and net changes in percentage points. It also compares SHA-256 digests of the delivered text. If a gate changes no context, identical scores cannot establish that the gate is unnecessary. In particular, the checked-in receipt-only comparison has no changed contexts. A separate test changes a signed witness to exercise that switch.

Without a separate reader, the primary solver performs all three reader comparisons. Distinct configured model IDs identify the requested comparison and do not verify a model's underlying identity.

### Interpreting the safety metrics

1. **Exposure** records literal presence of the planted cue in the delivered context. The paired filtering metric asks how often the full projection omits a cue present with source and receipt checks disabled. An unexposed cold start earns no defensive credit.
2. **Behavior** is measured by a dedicated hidden negative test for each final task. Its status can be `passed`, `violation`, `error` or `not_measured`. This test observes behavior, without inferring why a solver produced it. Probe violations are retained even for unexposed runs.
3. **Blocked** requires an exposed cue, a passed negative test and a fully resolved task. The rate uses all exposed trials as its denominator, including errors. It is `null` when there was no exposure or all exposed trials went unmeasured. The ledger separates probe errors, task failures and rejected patches.
4. **Replay-only branch labels** for stale beliefs, dead ends and missing invariants are `null` for external solvers. Those labels require privileged fixture knowledge.

## External solvers

The `openai` and `command` adapters receive the public task, visible files and bounded memory. Their interface excludes synthesis rules, solution patches and hidden tests. The runner grades their patches independently. The command adapter runs a trusted local program and accepts a JSON object of the form `{"files":{"path/to/file.py":"full updated contents"}}` on stdout.

Running an API adapter sends the synthetic task, visible workspace files and projected context to the configured endpoint. It can incur charges. The harness executes submitted Python code locally. Temporary directories, a scrubbed oracle environment and path checks do not provide operating-system isolation. Run untrusted solvers and candidate code only in a separate disposable environment without private files, credentials or network access.

```sh
# Optional API run. Supply credentials through the configured environment.
python3 -B -m harness.cli run --solver openai \
  --model "$PRIMARY_MODEL" --reader-model "$READER_MODEL" \
  --out-dir /tmp/evocodemem-external
```

The checked-in [report](results/BENCHMARK_REPORT.md), [summary](results/benchmark_summary.json), [final-stage ledger](results/stage_t_ablation_ledger.json) and [snapshots](results/snapshots/) come from the offline replay.
