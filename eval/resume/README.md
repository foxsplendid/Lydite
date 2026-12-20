# Cross-model task recovery on two public histories

Both cold and automatic readers completed both three-stage tasks. Recovery withheld obsolete test reports, but the two chains together used 16.0% more estimated model-visible text. The experiment demonstrates handoff feasibility. It provides no measured improvement in task success or resource efficiency.

## End-to-end audit

In an isolated store at `65b8724`, we recorded a requirement, a test outcome and a draft decision. We saved a second checkpoint without proposals, started a fresh reader, then changed the test evidence.

| Boundary | Observed behavior |
| --- | --- |
| Save and retry | Repeating the first payload and key was idempotent. |
| Discover | The latest frame lacked the first requirement. Normal confirmed search returned zero hits for it. |
| Recheck | With the old IDs, `plan_fold` kept the requirement, withheld the changed result and left the decision for review. Without IDs it retained nothing. |
| Recover on this branch | `resume_task` found the still-matching requirement across checkpoints without IDs. It returned the record as unconfirmed data. |
| Correct and retire | A competing draft could survive after a same-name confirmation. Archiving a retraction could remove the link protecting a draft. Regression tests now cover both cases, including archive preview, execution and identical re-proposal. Earlier missing links cannot be recovered this way. |

See the [regressions](../../tests/test_task_resume.py) and [user guide](../../docs/USER_GUIDE.md#recover-observations-across-checkpoints). The host must still recognize a task boundary and provide evidence. This experiment automates those steps at known release and test boundaries in [host.py](host.py). There is no default agent hook, automatic extraction of arbitrary chat decisions or change to the review requirement.

## Design and scoring

The [plan](plan.md), [task text and budgets](protocol.py), [public file manifest](fixtures.json), scoring rules and collection adapter were fixed before the answers. The requests are scoped adaptations of historical changes. The projects, code, generated edits and executed checks are real. Each stage uses the previous model's edited source. Reference implementations serve only as controls and scoring inputs.

| Project | Stage 1 | Stage 2 | Stage 3 | Model order |
| --- | --- | --- | --- | --- |
| CPython | [Hyphen-aware splitting](https://github.com/python/cpython/commit/b81c833ab51fb7d7f0f8eaace37f60ef7455aa85) | [Trailing space at zero room](https://github.com/python/cpython/commit/1c598e04361dbfc9cf465f3a02f83715c11b028c) | Review and avoid needless edits | Astra → Sol → Astra |
| Colorama | [Relative cursor controls and export](https://github.com/tartley/colorama/commit/16d1399d2131934a6abee86a820aecf4727f1bf1) | [Position and clearing](https://github.com/tartley/colorama/commit/543f99a113873896fc16819d35e0f76c9245c9bd) | Add window title and preserve prior behavior | Sol → Astra → Sol |

We used GPT-6.3 Astra and GPT-6.2 Sol with medium reasoning in 16 fresh sessions. Each was instructed to read a single packet, then return exact replacements and a short summary. Channel isolation relied on instructions. The models could see the current request, the relevant source and the assigned history. The test code, future outcomes and reference edits were withheld. There were no retries of submitted answers. Each reader was limited to four historical observations and 600 estimated history tokens, three edits and 2,400 replacement bytes.

[Checks](checks.py) run 46 upstream tests from five wrapping classes at each CPython stage. Colorama uses 16, 29 and 32 checks against pinned outputs and the package's static exports. A passing tree must remain unchanged on a review with no failure. The runner verifies that the original and first-stage reference trees fail the next change and that the final controls pass. The CPython final control applies the later guard to the first version. This avoids unrelated changes between interpreter versions.

## Recorded results

Both first-stage writers passed. The second-stage comparison uses the same two first-stage trees in all five conditions. Estimates sum each packet and the canonical JSON answer across both projects.

| Second-stage condition | Passed | Readers shown obsolete pre-edit report | Estimated visible tokens |
| --- | ---: | ---: | ---: |
| Cold | 2/2 | 0/2 | 2,032 |
| Writer summary | 2/2 | 0/2 | 2,130 |
| Saved records without rechecking | 2/2 | 2/2 | 2,309 |
| Automatic recovery | 2/2 | 0/2 | 2,435 |
| Host supplies original request | 2/2 | 0/2 | 2,284 |

Only cold and automatic conditions continued to stage three. Both kept all earlier checks passing. Neither changed the already correct wrapping function. No inherited failures occurred. Stage three required a new Colorama edit in both conditions.

| Condition | Complete chains | Shared writers | Second readers | Final readers | Total estimated visible tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cold | 2/2 | 2,132 | 2,032 | 1,930 | 6,094 |
| Automatic | 2/2 | 2,132 | 2,435 | 2,504 | 7,071 |

Each automatic handoff withheld one changed report per project at stage two and three per project at stage three. Counts across reads overlap. The automatic input still included the original Colorama deferral after the deferred features shipped. An unchanged request file can describe an obsolete plan. The current task explicitly took precedence. Exposure to a record does not show the reader relied on it.

Collection rebuilt prior checkpoints for each automatic reader in a temporary database using fresh in-process MCP servers. After collection, we switched the replay adapter to one durable store per automatic trajectory and a new stdio server process per write or read. We also removed an unused import in the scorer. All 16 packet hashes, edited trees, test outcomes and cost records match the [collected answers and ledger](trial.json). The scoring rules and answer selection stayed fixed.

Host checkpoint requests are counted separately. The persistent replay sends eight writes totaling 2,276 estimated serialized payload tokens. Rebuilding first-stage history during collection adds 1,173, for 3,449 across the four recorded handoffs. These are local request sizes. Model-visible estimates exclude host traffic, system prompts, internal reasoning and tool overhead. No billing, latency or actual token metering was collected.

Two independent histories and multiple readers of the same code cannot establish a population effect. A public solution may already be familiar to a model. The next test should use fresh tasks where the code alone cannot reveal the agreement, including an explicit replacement, a withdrawal and a no-relevant-history case. Score correct behavior, erroneous carryover and total effort together.

## Reproduce

Use a trusted checkout with Python 3.11 or 3.12. From the repository root, set `FIXTURES` to a directory containing the nine exact public files in [fixtures.json](fixtures.json). If needed, this optional download step contacts only the public URLs listed there and writes to a fresh temporary directory.

```sh
export FIXTURES="$(mktemp -d)"
python -BS - <<'PY'
import hashlib, json, os, pathlib, urllib.request
folder = pathlib.Path(os.environ["FIXTURES"])
manifest = json.loads(pathlib.Path("eval/resume/fixtures.json").read_text())
for name, item in manifest.items():
    with urllib.request.urlopen(item["url"], timeout=30) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise ValueError(name)
    with (folder / name).open("xb") as output:
        output.write(data)
PY
```

The following command works offline. It verifies the recorded trial and public file hashes before executing the pinned Python sources and reviewed edits in temporary workspaces. Run only trusted code. Replay checks recorded responses without calling a model or estimating variation across new generations.

```sh
python -BS -m eval.resume "$FIXTURES"
```

Expected final line is `Reproduced 16 prompts, edits, test outcomes and cost records.`
