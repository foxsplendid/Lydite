# Development Workflow

How changes to Lydite are branched, verified, and released.

## Branches

| Branch | Purpose |
| --- | --- |
| `main` | Public release branch; receives verified merges and annotated version tags. |
| `develop` | Shared development branch for engineering, Cognitive Horizon experiments and integration testing. |

These are the two long-lived branches. The core on `develop` is feature-frozen at `0.2.0.dev0` while reliability and release checks run. Keep the development interpreter and `LYDITE_HOME` separate from stable installations. A development build is not a release.

For independent review, give the reviewer a specific revision, the relevant
public inputs and the acceptance criteria. Collect proposed changes in an
isolated copy. The integrator checks the diff and reproduces the tests before
applying changes to `develop`. Keep the history used by the replay tests intact.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `ci:`, `chore:`). Keep commit summaries concise and factual.

## Pre-Merge Verification Checklist

Run the full verification suite locally before merging into `develop` or `main`:

```bash
python -m compileall -q lydite eval tests
python -m unittest discover -s tests -v
python eval/continuity_eval.py
python eval/ablation_runner.py --include-m4-plus
python eval/history_transfer.py diagnose
(cd benchmarks/evocodemem && python -B -m unittest discover -s tests -v)
python -B browser-capture/tests/test_extension.py
python tools/check_public_tree.py
```

- Every behavior fix must include a deterministic regression test in `tests/`.
- Evaluation scripts (`eval/continuity_eval.py` and `eval/ablation_runner.py`) operate strictly inside isolated temporary directories and never read real user stores or agent logs.
- Keep `lydite/__init__.py`, `pyproject.toml` and `uv.lock` in sync. Check with `uv lock --check --offline`.

### Release checks

1. Build a wheel from the candidate tree, install it in a fresh environment, and run `lyd doctor --json` outside the checkout. Match its version to the package metadata and MCP `initialize` response. Check the data root before any write.
2. With a disposable project, run the generated SessionStart command and a fresh MCP server against the same store. Follow the [task workflow](USER_GUIDE.md#resume-a-task-on-develop) through pending replacement, approval, withdrawal and task closure. Check that a separate task stays visible.
3. With synthetic data, keep one untouched 0.1.0 store and its `lydite-export/1.0` export. Test migration on a copy. In a separate empty root, preview `lyd import FILE` before `lyd import FILE --run`. Check retrieval and repeat the import for idempotence. Check that a `lydite-export/1.1` round trip requires fresh local task approvals.
4. Verify that 0.1.0 rejects 1.1. Roll back by selecting the original interpreter and untouched store. Never point the earlier binary at a migrated store. A structured export omits local approvals and captured sessions.
5. Require passing checks on the exact candidate, including Linux, macOS and Windows CI, before merging into `main`. A release tag, publication and switching live data roots are separate decisions.

## Research checks

`eval/continuity_eval.py` and the M4/M4+ cases in `eval/ablation_runner.py` are deterministic kernel checks. [EvoCodeMem](../benchmarks/evocodemem/README.md) runs a separate synthetic suite. Its default solver has access to fixture solutions. The [report](../benchmarks/evocodemem/results/BENCHMARK_REPORT.md) distinguishes cue exposure from observed violations and reports denominators.

### Cross-model task recovery

Follow the [paired pilot instructions](../eval/resume/README.md) to prepare nine pinned public files. Run `python -BS -m eval.resume "$FIXTURES"` from the repository root. The offline replay checks the actual model edits, request digests, test results and estimated text costs across fresh MCP processes. It does not contact models.

The [eight-project lifecycle follow-up](../eval/lifecycle/README.md) uses separate fixtures and compares current drafts with three alternatives. Run `python -BS -m eval.lifecycle "$LIFECYCLE_FIXTURES"` to replay the frozen trial and the separate review-status diagnostic.

The [six-visit maintenance study](../eval/task_review/README.md) exercises explicit local approval, invalidation, deferral and recovery. Run `python -BS -m eval.task_review "$TASK_FIXTURES" --supplement` to check the 84 primary sessions, additional upstream tests and four seventh-visit responses. Keep the primary and additional results separate.

The [on-demand continuation study](../eval/continuation/README.md) uses four new defects and checks long histories against pinned upstream tests. Run `python -BS -m eval.continuation "$FIXTURES" --diagnose --release` for the primary trial, import sensitivity and separate release handoff. Run `python -BS -m eval.continuation.limits` for the offline 800-reference boundary.

### Keyword handoff pilot

Run `python -B eval/history_transfer.py diagnose` in a checkout with the four pinned Git revisions. The pilot reads historical source with `git show` and never imports it. Across three successive changes in this repository, five cases each start with three functions lacking a keyword. All failures are folded via MCP. A fresh server retrieves the handoff after the code changes. An independent AST check scores explicit parameter declarations. This check cannot establish runtime correctness.

| Anchor | Still-valid failures retained / 10 | Unnecessary retests / 10 | Correctly reopened / 5 | Stale blocks / 5 |
| --- | ---: | ---: | ---: | ---: |
| `file_blob` | 0 | 10 | 5 | 0 |
| `symbol_ast` | 5 | 5 | 5 | 0 |

For a separate writer/reader smoke test, keep the repository and scorer outside the model context. Use a fresh reader for each condition and pass only the JSON from the preceding command. Use the same writer choices for every condition. The memory text cap is 600 estimated tokens per case. No API is called by the script.

```sh
python -B eval/history_transfer.py observe
# Save the writer's JSON mapping in a scratch file outside the repository.
python -B eval/history_transfer.py resume --condition symbol_ast < "$WRITER_JSON"
# Save a fresh reader's answer mapping separately for each condition.
python -B eval/history_transfer.py score < "$READER_JSON"
```

The writer selects previous failures to retain or skips a case. The reader chooses one function to inspect per case. An explicit `null` counts as an abstention. Missing case IDs are errors. Compare `cold`, `history` (all prior observations), `summary` (one sentence about selected failures), `file_blob` and `symbol_ast`. The last two generate frames from the same selections.

In one same-model smoke test with fresh sessions, the writer retained 8 of 15 attempts. All eight selected functions changed, so both anchor types recommended the same eight retests. The five still-valid failures that structural checking could have retained had already been discarded by the writer.

| Case | Saved by the writer | First choice in every reader condition |
| --- | --- | --- |
| capture | `_propose_validated_tx` | `_propose_validated_tx` |
| evidence | `_session_trust_map_ro`, `fetch_entry_evidence_ro` | `fetch_entry_evidence_ro` |
| lookup | `search_entries` | `search_entries` |
| validation | `verify_anchor`, `scan_and_mark_stale` | `verify_anchor` |
| visibility | `get_entry`, `search_entries` | `get_entry` |

All five readers scored 5/5, including the cold start. Summed across the five cases, estimated memory tokens were 0 for cold start, 293 for history, 124 for a one-sentence summary, 625 for file anchors and 672 for symbol anchors. The excerpts exclude the common task and model response. Function names alone were informative. These cases exercise the protocol and do not establish a reader benefit. Use new repositories and independently tested patches to evaluate coding gains.

### Runtime handoff experiments

The [three-release pilot](../eval/handoff/README.md) replays two rounds of note selection and two reader models' allowlist edits against real vendored functions. It also includes a separate CPython test of stale failure records when runtime data changes. The additional commands require local wheels or interpreters and run outside the default test suite.

The [public repair pilot](../eval/repairs/README.md) adds eight pinned repositories, two readers and five conditions. Run `python -B -m eval.repairs replay "$REPOS" --full` with the local Git mirrors described there. The optional upstream regression check needs a separate test environment. The [call dependency diagnostic](../eval/repairs/README.md#when-entry-points-stay-unchanged) uses disposable workers and leaves normal capture behavior unchanged.

The [multi-stage pilot](../eval/stages/README.md) adds four independent Git histories, model-selected inspections and a second repair. The main replay uses later upstream parents. A separate continuation uses the actual earlier edits. Run `python -B -m eval.stages replay "$REPOS" --full` for the recorded observations and hidden checks. Use the pilot's separate pytest commands for combined verdicts. The full affected modules detect regressions missed by both the new upstream tests and the initial hidden checks.

The [two-module cases](../eval/stages/README.md#two-module-repairs) separate changing test evidence from earlier task requirements. The pinned Marshmallow case needs Python 3.11. Use the [replay commands](../eval/stages/README.md#offline-replay) for both histories. Run `python -B -m eval.stages.retrieval "$REPOS"` for the separate lexical search and four-slot planning diagnostic. All draft stores are temporary.
