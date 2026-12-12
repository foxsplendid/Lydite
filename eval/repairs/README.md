# Patch handoffs across public Python repositories

On 2026-12-12 both readers passed **all eight tasks in every condition**. Function checks kept eight accurate observations that file checks would have discarded. That did not improve repair success or reduce total probe requests. Even excluding writing, the estimated reader text cost increased in every memory condition.

This is a small pilot of single-function repairs. The complete faulty function and a behavioral specification were visible. The fixes may be familiar from training. There is one response per repository, model and condition, with eight independent repository units at most. The 80 submissions do not constitute 80 independent tasks. All within-reader paired success differences were zero, with no discordant pairs for the [repository sign-flip test](../handoff/stats.py). These data cannot establish equivalence.

## Design

Each row links to the upstream fix. The [case definitions](cases.py) pin the earlier writer prefix, the exact parent of the fix, the fix itself and its changed test path. These projects were separate from the earlier Lydite and pip pilots. Cases were selected manually for reproducible Python behavior, a localized edit and an upstream regression test. Differences in the old and current source were visible to the experiment designer.

| Upstream fix | Editable routine | Writer prefix | Repair base |
| --- | --- | --- | --- |
| [more-itertools/more-itertools](https://github.com/more-itertools/more-itertools/commit/ab72fc8a4e120678525c3e2b67203c6cea462204) | `unique_in_window` | `ffcfe0b4` | `c8baa10e` |
| [python-humanize/humanize](https://github.com/python-humanize/humanize/commit/11e62eeedb8990298c3612af82376dc2344d24f8) | `naturalsize` | `922c5479` | `a0602c70` |
| [mahmoud/boltons](https://github.com/mahmoud/boltons/commit/8ba3a7fa0d99b73f7f43c1aed82c571b941eecea) | `daterange` | `d931428f` | `6c7fa3e0` |
| [dbader/schedule](https://github.com/dbader/schedule/commit/1dab2d43acb6920dfa4c112a4b1c1f92e22f57f2) | `Job.at` | `3108fc31` | `b3e75d28` |
| [tkem/cachetools](https://github.com/tkem/cachetools/commit/bb4b37cfc76ba42707db59a90220bf724393d263) | `TTLCache.expire` | `4d11ef92` | `726b0111` |
| [python-semver/python-semver](https://github.com/python-semver/python-semver/commit/bc41390f388d88114e8529b17fe145c5af390cbb) | `_comparator` | `757ada63` | `bd97cfcd` |
| [pytoolz/toolz](https://github.com/pytoolz/toolz/commit/c696ac6f3c2962b370fe8dda78c64cf2564e1457) | `merge_with` | `f34a534e` | `adc70fd6` |
| [pallets/click](https://github.com/pallets/click/commit/1a4d8c1bb1e8f8e214ede7223bd2c05dc2ce006a) | `Choice.get_metavar` | `874ca2bc` | `02046e7a` |

1. The host ran four specified probes per prefix. A fresh writer received the subsystem topic and those outcomes, with no repair description, new source or future results. Writers alternated between GPT-6.3 Astra and GPT-6.2 Sol. Each chose up to two exact observations. The reasons were recorded separately. This measures selection under a fixed budget. The host chose the probes and checkpoint.
2. For each verification policy the host wrote the selected facts as drafts with `fold_context`, changed the temporary source tree and used `plan_fold` from a fresh MCP server. Only retained drafts were retrieved and checked against the old measurements. The experimental host rendered the excerpts. This does not change ordinary briefing or confirmation behavior.
3. Both readers used the same frozen selection per task and medium reasoning effort. Each fresh session received the current numbered body, issue, four probe labels and one historical context. The prompt did not name the condition. Sessions were assigned by a deterministic hash order, with concurrent execution and transport retries. The allowance was 600 estimated historical tokens, one optional batch of up to two probe results and 1,800 UTF-8 bytes for any disjoint line edits within the body. Empty edits count as an abstention and a failed repair.
4. The scorer applied the edits to the real parent source in a disposable directory. All 27 defect checks failed on their respective parents and passed on the fixes. All 31 preservation checks passed on both. The upstream body alone also passed on each parent. Only tasks passing every applicable check count as repaired. The independent checks and reference edits were unavailable to the readers.

The [trial](trial.json) records every writer selection, reason, assigned model, prompt digest, probe request, raw edit and evidence decision. The collection protocol and the reviewed trial have separate SHA-256 checks. No model calls are needed to replay them.

## Reading outcomes

Each row covers eight repairs. An unchanged probe repeats an earlier result on the same input, even if the reader never saw it. A changed probe produces a different result. Requests came from 25 batches across 80 sessions.

| Reader | Context | Passed | Unchanged probes | Changed probes | Batches | Reader text | With writer |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Astra | `cold` | 8/8 | 4 | 1 | 3 | 6470 | 6470 |
| Astra | `history` | 8/8 | 3 | 2 | 3 | 6889 | 6889 |
| Astra | `saved` | 8/8 | 3 | 2 | 3 | 6643 | 9559 |
| Astra | `file` | 8/8 | 3 | 2 | 3 | 6800 | 9716 |
| Astra | `symbol` | 8/8 | 5 | 2 | 4 | 6742 | 9658 |
| Sol | `cold` | 8/8 | 3 | 1 | 2 | 6535 | 6535 |
| Sol | `history` | 8/8 | 2 | 0 | 1 | 6974 | 6974 |
| Sol | `saved` | 8/8 | 3 | 1 | 3 | 6759 | 9675 |
| Sol | `file` | 8/8 | 2 | 0 | 1 | 6816 | 9732 |
| Sol | `symbol` | 8/8 | 1 | 2 | 2 | 6803 | 9719 |

- `cold` supplies no earlier results. `history` supplies all four per task. `saved` supplies the two writer choices without verification. `file` and `symbol` use the same choices but withhold results where file or function evidence changed. Withheld results are replaced by a recheck cue. A retained result is still labeled historical.
- Nine of 32 old outcomes changed. Writers kept 11 of the 23 still-accurate results and five obsolete results. File changes blocked all 16. Function checks blocked the five obsolete results plus three accurate ones. `history` exposed nine obsolete results per reader and `saved` five. Exposure does not show that the patch relied on a result.
- The two cold readers made nine requests. Seven returned unchanged outcomes. Only two of those seven were covered by retained observations, both for base-class cache lookup. In a separate replay with all 32 facts, 14 passed function verification and none of those had changed outcomes. Coverage of the seven requests stayed at two. The remaining five involved Click's type and display helpers and the cache's timed lookup. Increasing capacity alone would not recover these requests.
- `symbol` made ten requests, six unchanged and four changed. Astra repeated one more unchanged probe than cold start and Sol repeated two fewer. There is no consistent reduction across readers.

Text costs use [Lydite's estimator](../../lydite/folding.py). Reader text includes the full prompt, probe letters and replies, and submitted JSON. The historical excerpt is part of the prompt. The final column charges one full writer pass of 2,916 estimated tokens per reader for the three selection-based conditions. Across both models, sharing that writer pass once gives 16,461 for `symbol` versus 13,005 for `cold`. Reader text alone was 13,545 for `symbol`. These estimates exclude host instructions, transport commands and retries, hidden reasoning, common prefix generation, test execution and billing. The host precomputed 32 current results and delivered only the requested ones. Requested probes measure information demand, not elapsed tool time or avoided CPU work.

For the entire main study, the host recorded 8 writer and 80 reader responses. The 59,828 estimated reader input tokens, 6,493 output tokens and 1,110 probe tokens add to 67,431. Charging the shared writer once gives 70,347. The separate eight-writer order check adds 2,933, for **73,280 estimated visible tokens** across the 96 completed sessions. The `cost` object reports this accounting separately from hypothetical per-condition costs.

### Protocol exceptions and sensitivity

- The first schedule writer session did not submit. A fresh Sol session used the same packet. The toolz writer used 184 characters for a 180-character reason. After this was found, before readers ran, the host recorded the excess without truncation and enforced the two-key limit separately. The reason was never supplied to readers.
- Four Sol sessions (18, 69, 75 and 78) needed direct delivery after sessions stalled without a recorded answer or probe. The operator relayed the same body, history and probe allowance. Only 78 requested a result. There were no retries after an answer. Excluding all five conditions for each affected model and task leaves 60/60 successful repairs. The remaining `symbol` and `cold` groups made nine and five requests respectively. Data from attempts without responses are unavailable for text cost accounting.
- The original writer example used AC and six writers chose those letters. An exploratory control used eight new sessions with the same models, rotated the outcomes and labels together from ABCD to BCDA, and kept the example. Six writers chose the same pair of facts, 14 of 16 observations overlapped, and no writer chose the same pair of letters. These responses did not replace the primary selections. One rotation does not isolate position effects from sampling variability.

## Follow-up checks

The following analyses were added after the main protocol was frozen. They cannot change the primary scores.

### Upstream test bodies

[upstream.py](upstream.py) extracts the selected test functions and decorators from the pinned fix trees and runs them against the parent, the fix and the distinct proposed sources. The runner supplies minimal imports, a Click runner fixture and small unittest wrappers. It uses `collections.abc.Mapping` for legacy Toolz and imports the relevant modules directly where package metadata is unavailable. No upstream assertion is edited.

With CPython 3.12.16, pytest 8.4.2 and mock 5.2.0 there were 82 collected checks across the eight projects, including 68 parameterizations for humanize. Fourteen checks failed on the parents, with at least one per project. The fixes passed all 82. All 30 distinct patched sources passed their corresponding tests, accounting for 80 submissions. This is a focused check of public regressions. It does not run full upstream suites or test the packages as installed distributions.

### When entry points stay unchanged

[dependencies.py](dependencies.py) tests a separate transition from parent to fix in three deliberately chosen projects. It captures local Python calls during the original probe and registers only the entry point, its file, or its symbol plus immediate callers and callees. Nested wrappers are bound to their enclosing definition. The host collects the old trace before the fix is applied. The kernel receives ordinary anchors. The fixed result is used only for scoring.

| Evidence | Obsolete retained / 3 | Obsolete reopened / 3 | Accurate retained / 6 | Unnecessary rechecks / 6 |
| --- | ---: | ---: | ---: | ---: |
| Entry file | 2 | 1 | 4 | 2 |
| Entry function | 3 | 0 | 6 | 0 |
| Entry and adjacent calls | 0 | 3 | 3 | 3 |

- Click's `Parameter.make_metavar` calls `Choice.get_metavar` in a different file. A hidden option changed from values to a type label. A visible option still showed the same values, even though it had used the same callee.
- Toolz's curried facade forwarded a single mapping to the changed implementation. The original error disappeared for a `UserDict`, while a plain dictionary continued to work.
- SemVer's `Version.__eq__` retained its body while the decorator changed dispatch. A derived receiver comparing a base instance switched from raising `TypeError` to returning `NotImplemented`. The reverse direction still returned true.

The other three controls bypassed the changed behavior. Tracing is confined to these disposable workers, captures only source identifiers, and makes no claims about unobserved branches, deeper dependencies, native functions or external data. A changed dependency warrants a recheck. It cannot establish which inputs changed behavior. No tracing is enabled in the production kernel.

## Reproduce locally

Use a disposable, non-privileged environment with Python 3.11 or 3.12, Git and the pinned public history. The primary replay needs no API, private Lydite home or third-party Python install. The runner never fetches objects or installs upstream packages. If a mirror lacks an object, fail the run instead of substituting a release.

From the checkout root, point `REPOS` at a scratch directory containing one bare repository named `<project>.git` per row. To populate a new directory explicitly from public GitHub, run

```sh
REPOS="$(mktemp -d)"
python -B -c 'from eval.repairs.cases import CASES
for case in CASES:
    print(case.repo)' |
while read -r repo
do
    git clone --bare --single-branch "https://github.com/$repo.git" "$REPOS/${repo#*/}.git"
done
```

Validate both controls before replaying the reviewed responses.

```sh
python -B -m eval.repairs check "$REPOS"
python -B -m eval.repairs replay "$REPOS" --full
python -B -m eval.repairs.dependencies "$REPOS"
```

`check` executes pinned modules under `-I -S -B` with a temporary working directory, a temporary home and a six-second per-process timeout. `replay` also checks the recorded answers and protocol digests before applying edits. Python isolation does not sandbox hostile code. Only the reviewed bundled trial is executable by this CLI. A fresh run must be reviewed separately.

For the optional upstream cross-check, provision the test tools in a separate environment. The three commands below require access to the specified Python and packages.

```sh
uv venv --python 3.12 "$REPOS/pytest-env"
uv pip install --python "$REPOS/pytest-env/bin/python" pytest==8.4.2 mock==5.2.0
"$REPOS/pytest-env/bin/python" -B -m eval.repairs.upstream "$REPOS"
```

For new sessions use a fresh directory, with the operator and the grader outside the actor context. Deliver only the single task at the assigned number through the generated local channel. A writer sees four old observations and no repair prompt. Each reader gets a fresh context, at most one optional probe batch and a single submission. The channel relies on actor compliance and provides no access control.

```sh
SESSIONS="$REPOS/tasks"
python -B -m eval.repairs writers "$REPOS" --sessions "$SESSIONS"
# Assign 00 through 07, then freeze those responses before preparing readers.
python -B -m eval.repairs readers "$REPOS" --sessions "$SESSIONS"
# Assign 08 through 87. The optional position check uses independent writers.
python -B -m eval.repairs rotate "$REPOS" --sessions "$SESSIONS"
# Assign 88 through 95. Collection never executes a proposed patch.
python -B -m eval.repairs collect "$REPOS" --sessions "$SESSIONS" > "$REPOS/new-trial.json"
```

Invoke `python -IBS "$SESSIONS/channel.py" NN` for the assigned two-digit ID. The same command accepts `ask AC` for example, or `submit` with the answer on stdin. Only the operator should have access to the grader, other sessions and unrequested answers.
