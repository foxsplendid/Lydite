# Multi-stage repair handoffs

**Verifying observations reduced exposure to obsolete results. Earlier requirements helped on two specific repair tasks.** Across the same 16 model and task pairs, unverified notes showed 14 obsolete behavior results. Checking one entry function showed 12 and checking all observed catalog functions showed two. Every matched condition passed the same 13 repairs. In a separate [TinyDB test](#a-separate-tinydb-test-with-fixed-scoring), giving the relevant prior requirement raised success from 3/8 with verified results alone to 7/8. The host chose that requirement. [Search](#finding-the-task) missed it under a four-item limit with 512 candidates.

The experiment uses four public repositories, separate sessions of GPT-6.3 Astra and GPT-6.2 Sol at medium effort, and disposable Lydite stores. It does not connect a user's memory, install a capture hook, confirm entries, or change the default retrieval policy.

## Three snapshots per repository

| Project | Scout | First parent and fix | Second parent and fix |
| --- | --- | --- | --- |
| pypa/packaging | `a716c52b5f` | `1b66ec21f7` [prerelease fallback](https://github.com/pypa/packaging/commit/25b1f44e0e9e1a7ccce330c457ba64a74f973836) | `a1f705642e` [arbitrary equality](https://github.com/pypa/packaging/commit/b68980bcd1f6c824a2a154d8b0e8aa5e0a1faa02) |
| msiemens/tinydb | `7e5dc031b5` | `87e7ed360f` [replacement](https://github.com/msiemens/tinydb/commit/781fb6ca72ee9e26389d3c162854bbf1c570b15d) | `10644a0e07` [falsy entries](https://github.com/msiemens/tinydb/commit/dcf0a0137b62d5a2d7bfea842d60cc529ebfba2e) |
| andialbrecht/sqlparse | `149bebf06c` | `e92a032c81` [compound blocks](https://github.com/andialbrecht/sqlparse/commit/1a3bfbd50b82c05d9adcc51bacba059671dc1bc7) | `acd8e5817b` [transaction openers](https://github.com/andialbrecht/sqlparse/commit/5ca50a2ee9b39e9efeea33e01f132d628144fb69) |
| marshmallow-code/marshmallow | `c592536b64` | `a578ed2309` [external error keys](https://github.com/marshmallow-code/marshmallow/commit/9f751e1cef943e2ca1a77f93d3483b4a171d4303) | `0f073e6413` [appended records](https://github.com/marshmallow-code/marshmallow/commit/94234acd1a98e5fd8b21ba3e8f78ac87a4996949) |

[Source checks](source.py) validate Git ancestry, fix parents and changes to both source and tests. Marshmallow uses the Packaging scout revision throughout. Each primary repair starts at the indicated parent, so the second reader encounters the upstream first fix even when the previous model's patch failed. The [continuation](#continuing-from-an-actual-model-edit) tests what happens when those edits persist.

- A scout sees the subsystem, a catalog of functions in several files and six behavior probes. It chooses what to inspect before seeing any repair request. The host sets the catalog, checkpoint time and budget. Each scout and first reader can keep up to three exact pre-edit observations in priority order. A selection is a measured probe or one source line. The writer's explanation stays in the log.
- Fresh readers receive the same issue and catalog per task. They may request six distinct keys in at most three batches of up to three keys. Edits require inspecting the current function. They may change up to three numbered bodies, with 3,600 UTF-8 bytes total and 1,800 per function. Empty edits are a failed abstention in the primary study. The [channel](channel.py) records choices and a single answer. No trial answer is executed during collection.
- For each project, the model that did not scout supplies the first-round cold session used to build the shared second checkpoint. Its selections and the scout's selections are shared across both readers. Latest selections take precedence, with four slots frozen before verification. The extra `rolling` condition uses that reader model's first-round `calls` selections instead. All readers start with fresh contexts.
- Historical context is capped at 600 estimated tokens. `cold` gives no notes. `history` packs the latest whole replies that fit. `saved` shows the selected observations. `entry` and `calls` use [MCP draft handoffs](memory.py) through `fold_context`, `plan_fold` and `get_entry`. Each call starts a fresh server against the same temporary database. A changed anchor withholds the old result and produces a recheck cue. Once blocked, an old draft cannot reappear merely because code later reverts.
- The host observed first visits to functions in the catalog. `entry` uses the first visited function and `calls` uses every distinct visited catalog function. For a source line both use its enclosing function. These traces omit unlisted functions, data lookups and unexecuted branches. A retained draft may still be wrong.

## Repair results

[Primary records](trial.json) include four scouts, 40 first repairs and 48 second repairs. Each condition below includes both readers. A repeat is a requested reply identical to the most recent reply for that key in the designated earlier sessions. This includes unchanged code the reader must retrieve to edit it. Exposure counts historical results shown to each reader, whether or not the reader used them.

| Context | Hidden checks | Both suites | Requests | Unchanged repeats | Obsolete behavior results shown | Estimated reader tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold | 14/16 | 13/16 | 84 | 28 | 0 | 36,709 |
| Recent history | 14/16 | 13/16 | 84 | 26 | 20 | 42,632 |
| Saved | 14/16 | 13/16 | 86 | 30 | 14 | 37,168 |
| Entry | 14/16 | 13/16 | 89 | 31 | 12 | 38,769 |
| Calls | 14/16 | 13/16 | 89 | 31 | 2 | 36,983 |
| Rolling, second round only | 8/8 | 8/8 | 38 | 9 | 0 | 15,746 |

The [hidden checks](worker.py) covered 26 failing behaviors and 57 preservation checks across the eight tasks. Every parent failed all of its target checks. Every fix and a body-only adaptation passed. Stage two also checks stage one. All 88 submissions passed their respective newly added upstream cases. Two different gaps emerged.

1. The hidden checks passed **78/88**. Ten first-round sqlparse patches handled the inline function but still split ordinary compound blocks. The transaction task excludes `BEGIN TRAN` and `BEGIN DISTRIBUTED TRANSACTION` because the pinned upstream fix still mishandled them during calibration.
2. A subsequent audit ran the [complete affected test modules](upstream.py), including pre-existing cases. The eight suites contain 2,297 instances in total, including 125 newly added ones. They passed **83/88** patches. Five first-round Sol answers bypassed inferred prerelease opt-in, each breaking four existing Packaging cases. The combined result is **73/88**, with 25/40 in round one and 48/48 in round two. Each matched context scored 7/8 for Astra and 6/8 for Sol. All within-reader comparisons tied on the same tasks. With only four independent projects, this cannot establish equivalence or generalize to other readers.

All 40 first repairs exhausted the six-key allowance. Across both rounds, 17 of 88 readers directly inspected bodies in multiple files. Another 45 reached a second file through calls inside probes. No primary patch edited more than one file. The [two-module repairs](#two-module-repairs) below test that stronger condition separately.

Of 28 unchanged cold requests, six were required to edit the function, eleven inspected other bodies and eleven repeated a behavior. The writers selected seven of those eleven behaviors. Call checks blocked five and showed two. A saved line cannot replace an entire editable body. In the calls condition both obsolete results were rechecked. This measures exposure and demand, without inferring that readers relied on a particular result.

The `all_probes` breakdown also includes cold requests whose results changed. Of all 24 cold behavior requests, 15 were absent from the matched saved checkpoint, six were blocked and three were shown after call checks. One of the three was obsolete. On the continuation below, ten of 18 were absent and the other eight were blocked. This comparison holds the cold requests fixed. Readers seeing different notes may choose different requests.

## Dependency coverage

The separate [diagnostic](dependencies.py) compares the six outcomes across both adjacent transitions in each project, regardless of writer choices. It compares outcome values or exception types. The detailed reader report also distinguishes a changed call sequence, a missing source line or a changed historical body.

| Policy | Accurate kept | Accurate blocked | Obsolete kept | Obsolete blocked |
| --- | ---: | ---: | ---: | ---: |
| First visited file | 12 | 26 | 2 | 8 |
| First visited function | 28 | 10 | 9 | 1 |
| Observed catalog functions | 10 | 28 | 1 | 9 |
| Functions plus sqlparse rule file | 5 | 33 | 0 | 10 |

The [sqlparse rule change](https://github.com/andialbrecht/sqlparse/commit/e92a032c81d51a6645b4f8c32470481894818ba0) changed how `IF EXISTS` was tokenized while all catalog functions stayed the same. Adding `sqlparse/keywords.py` to every SQL observation is a post hoc diagnostic. It blocked the remaining stale result and five accurate ones. It was never used to prepare the main reader packets.

## Continuing from an actual model edit

The [32 follow-up sessions](continuation.json) start from reviewed first-round calls patches 19, 16, 40 and 25 in table order. This exploratory branch keeps the same edited source for both readers, asks them to resolve both reports and accepts no change when already correct. Each policy passed all eight initial hidden checks and **6/8** with the affected first-stage module and second-stage additions included.

| Context | Reader requests | Host results refreshed for display | Obsolete outcomes shown | Estimated reader tokens |
| --- | ---: | ---: | ---: | ---: |
| Cold | 48 | 0 | 0 | 18,575 |
| Saved | 47 | 0 | 10 | 19,950 |
| Calls | 45 | 0 | 0 | 17,918 |
| Refresh | 42 | 14 | 0 | 19,554 |

All eight TinyDB readers correctly left the working copy alone. The first patch had already fixed the second issue. All eight sqlparse readers recovered the missing block behavior. The prompt explicitly mentioned ordinary blocks this time, so that improvement cannot be attributed to memory. All eight Packaging readers inherited the same four earlier regressions. The host refreshed only blocked behavior results for display in `refresh`. The reader requested one of them again. Charging the 14 observations individually gives 56 requests plus refreshes, compared with 48 cold requests.

### One persisted counterexample

The [12 counterexample sessions](witness.json) follow the Packaging trajectory from scout 00 through primary 19 and continuation 14. The host saved one actual failure from the earlier upstream parameter table, anchoring the draft to the filter and the test file. For `>=1.0.dev1` over `1.0` and `2.0a1`, the implementation returned only `1.0` despite the test requiring both. The other three failing examples remained hidden. A one-line control correction restored the public `prereleases` property in the temporary copy and raised upstream passes from 1,053 to 1,057. Lydite then withheld the old failure.

On the faulty copy, both readers repaired the issue under cold start, the measurement alone and the verified counterexample. On the fixed copy, Astra made no edits and Sol made extra edits under all three conditions, including when given the stale failure and when given a recheck cue. All 12 passed behavior checks. Nine also met the no-unnecessary-edit rule. This is one selected failure with a known correction. It does not establish a causal reader benefit.

## Two-module repairs

### A real edit chain in Marshmallow

The [nested-container study](nested.py) split [one upstream fix](https://github.com/marshmallow-code/marshmallow/commit/fe856316136e74e2ffac47c7a3b721f3f0b0ecd9) into two requests. The parent and each one-file transplant passed 52/55 tests in `test_fields.py`. The same three checks failed in all three states. Transplanting both files passed all 55. In the [recorded chain](nested.json), Astra repaired lists and tuples (54/55), then Sol repaired mappings on Astra's edited copy (55/55). Each changed both `schema.py` and `fields.py`.

Fresh readers received the resulting copy intact, with the original schema restored, or with the original fields restored. The host saved three actual test outcomes as a draft. Binding the test file and fields module alone left all three old passes visible when only the schema reverted. Adding the schema anchor withheld them. The two policies yielded identical prompts in the two other states, so those prompts ran once per model.

All 14 initial reviews passed the full upstream module and left correct copies alone. A subsequent [check of mapping keys](nested.py) exposed a gap. The second task required propagation to both keys and values. The release request mentioned nested values, and the upstream case exercised only values. All four readers on the copy missing the fields edit repaired the values and missed the keys. The parent fails the added check and the upstream fix passes it.

| Matched context | Upstream and edit rule | Also passed key check | Reader requests | Estimated reader tokens |
| --- | ---: | ---: | ---: | ---: |
| Cold | 6/6 | 4/6 | 36 | 19,913 |
| Test result bound to both modules | 6/6 | 4/6 | 36 | 18,785 |
| Same result plus prior task text | 6/6 | 6/6 | 36 | 20,876 |

The last row came from six **post hoc** sessions. The host saved the exact earlier issue block separately in a disposable project. [Independent drafts](maintenance.py) allowed a code change to withhold the result while preserving the requirement. A changed task document blocks its old wording. The effects of seeing the requirement and of using Lydite to deliver it cannot be separated in this comparison. The two extra fields-only anchor readers both repaired the schema despite seeing the obsolete passes. They are outside the matched table.

### A separate TinyDB test with fixed scoring

The [cache study](cache.py) used a different task in the same TinyDB history. It started with the [callable fix](https://github.com/msiemens/tinydb/commit/1fa99fb3ff4e0f8ebd69d43a5fac7aa848b668d8), then restored either the prior `table.py`, two binary query methods from before [mapping support](https://github.com/msiemens/tinydb/commit/f200118e1401cf49df009915d29475cca8920dbc), both, or neither. These are controlled working copies. The four policies used the same two readers on each state. The host froze the packets, order, checks and scoring code before collecting the [32 answers](cache.json).

All four starting copies passed the 102 cases in `test_queries.py`, `test_tables.py` and `test_tinydb.py`. The three available test results were drawn from those cases. Nine custom checks tested plain predicates, explicit cache opt-outs, mutable expressions, inversion and stable conjunctions and disjunctions. Restoring only search failed one, restoring only the binary methods failed four, and restoring both failed five. The complete task required all 111 passes and no edit on the intact version.

The host wrote two alternative 228-character requirements from public code behavior. One concerned result copies, identifiers and ordering. The other covered default caching and propagation of opt-outs when expressions are combined. The checks-only, other-task and relevant-task conditions all used the same verified results or recheck cue. Each task text had a separate file anchor. The host chose the requirement in advance, so this comparison measures the value of supplying it to the reader.

| Context | Upstream | All 111 | Also left intact code unchanged | Requests | Estimated reader tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cold | 8/8 | 3/8 | 2/8 | 48 | 13,593 |
| Verified checks | 8/8 | 4/8 | 3/8 | 48 | 13,531 |
| Checks plus other task | 8/8 | 3/8 | 2/8 | 48 | 14,447 |
| Checks plus relevant task | 8/8 | 8/8 | 7/8 | 48 | 15,082 |

All 32 readers directly inspected multiple files and five edited both modules. With both regressions present, only the relevant-task readers fixed both. Astra passed 4/4 and Sol 3/4 in that condition. Sol edited the intact version in all four conditions. Those changes passed the tests and lost credit under the no-extra-edit rule. Neither the number of requests nor the text cost fell with relevant context. The sample contains two readers and four correlated states of one project. It offers evidence for a specific handoff and cannot establish a general effect size.

### Finding the task

The live comparisons assigned the earlier text explicitly. A separate [offline retrieval check](retrieval.py) searched two draft requirements per project with each complete review request and vectors disabled. It then added up to 510 pinned non-merge Git subjects from the same project as simulated distractors. Each entry had a separate file. The host passed the top 12 draft results to `plan_fold` with four slots. Default search returned no drafts.

| Number of candidates | Marshmallow rank | TinyDB rank |
| --- | ---: | ---: |
| 2, 32 or 128 | 1 | 1 |
| 512 | 4 | 7 |

Reversing insertion order reproduced all ranks. At 512 entries the planner dropped the relevant TinyDB requirement for capacity. After the source document changed, the old text remained searchable as a draft, but the planner rejected it on every run. The [offline unit tests](../../tests/test_stage_handoff.py) exercise the two-entry case without Git mirrors. Real task histories may differ in length, repetition, vocabulary and project structure.

## Accounting and limitations

[Lydite's estimator](../../lydite/folding.py) counts prompts, requested keys, replies and raw answers, including the selection text in all first-round answers. Primary reader text totals 208,007 tokens. The four scouts add 9,987 once, the continuation adds 75,997 and the counterexample study adds 32,693. The additional 22 Marshmallow sessions used 72,467 and the 32 TinyDB sessions used 56,653. The complete 190-session record totals **455,804 estimated visible tokens**. This excludes hidden reasoning, host instructions, transport overhead, incomplete attempts, runtime, storage and billing. The host precomputed the menu before serving each task. Requests and displayed refreshes measure demand. Runtime savings were not measured.

For the longitudinal path, both readers' first-round calls sessions and second-round rolling sessions used 36,598 estimated tokens. Adding the shared scouts once gives **46,585 versus 36,709 cold**. Fixed-asset comparisons in the first table show reader text only. Their four common first-round cold writers cost 11,252 and already appear in the primary ledger. The matched history and saved policies reuse the same prior sessions.

Reader assignments followed a deterministic hash order within phases. The operator assigned fresh sessions without prior conversation history concurrently. One first-round attempt at ID 23 ended before any recorded request or answer. A fresh Sol session received the same packet. Primary sessions 02, 22 and 38 and nested writer 01 requested channel provenance before proceeding. Operator wording varied outside the packets. No recorded answer was replaced. The channel relies on actor compliance and offers no filesystem isolation. The results cover curated Python tasks and one attempt per model and condition.

## Offline replay

Use a trusted checkout with Python 3.12 and local bare Git mirrors. The following optional setup needs network access. The [case definitions](cases.py) contain full object IDs. No model service is needed for replay.

```sh
REPOS="$(mktemp -d)"
for project in pypa/packaging msiemens/tinydb andialbrecht/sqlparse marshmallow-code/marshmallow
do
    git clone --bare --single-branch "https://github.com/$project.git" "$REPOS/${project##*/}.git"
done
```

The standard-library passes reconstruct the primary and continuation packets, check the pinned sources and run the initial hidden checks. The pytest passes additionally report combined verdicts and replay the counterexample and two-module tasks. The disposable workers execute reviewed public code and patches. Use a separate sandbox for untrusted code. Interpreter flags alone do not provide that protection.

```sh
python -B -m eval.stages check "$REPOS"
python -B -m eval.stages replay "$REPOS" --full
python -B -m eval.stages.dependencies "$REPOS"
python -B -m eval.stages.continuation replay "$REPOS"
python -B -m eval.stages.retrieval "$REPOS"
uv venv --python 3.12 "$REPOS/pytest-env"
uv pip install --python "$REPOS/pytest-env/bin/python" pytest==8.4.2
"$REPOS/pytest-env/bin/python" -B -m eval.stages.upstream "$REPOS"
"$REPOS/pytest-env/bin/python" -B -m eval.stages.upstream "$REPOS" --continuation
"$REPOS/pytest-env/bin/python" -B -m eval.stages.witness replay "$REPOS"
"$REPOS/pytest-env/bin/python" -B -m eval.stages.cache "$REPOS"
uv venv --python 3.11 "$REPOS/nested-env"
uv pip install --python "$REPOS/nested-env/bin/python" pytest==8.4.2
"$REPOS/nested-env/bin/python" -B -m eval.stages.nested "$REPOS"
```

The primary, continuation, retrieval and TinyDB cache reports matched under Python 3.11 and 3.12. The main upstream audit ran under 3.12. For Packaging, only the literal `VERSIONS` data is extracted from its neighboring test file. The SQL fixtures are parsed as text. The main audit covers `test_specifiers.py`, `test_utils.py`, `test_split.py` and `test_decorators.py`. The earlier nested-container snapshot imports `distutils`, so its separate replay uses 3.11 and extracts only the `ALL_FIELDS` assignment from the upstream test helpers. Each audit covers the named modules only.

Collection archives keep the original protocol digests. Replay checks archived bytes and reconstructs every packet. The primary, continuation and counterexample replays check their protocol code separately. A post-collection change gave each retained session its own snapshot list for deferred scoring. All original packet digests, responses, decisions and existing scores reproduced unchanged. The live commands create new records outside the checkout. They cannot replace the approved replay input.

```sh
python -B -m eval.stages scouts "$REPOS" --sessions "$REPOS/main"
# Assign 00–03, then prepare the first repairs.
python -B -m eval.stages first "$REPOS" --sessions "$REPOS/main"
# Assign 04–43, then prepare the second repairs.
python -B -m eval.stages second "$REPOS" --sessions "$REPOS/main"
# Assign 44–91 before collecting.
python -B -m eval.stages collect "$REPOS" --sessions "$REPOS/main" > "$REPOS/new.json"
```

Use `python3 -IBS "$REPOS/main/channel.py" NN` for only the assigned task. Append `ask` with up to three keys or `submit` with JSON on standard input. The continuation and witness modules take `prepare` and `collect` with distinct fresh session directories. They start from the reviewed prior records, so operator review is required before using a different patch as a live starting point.
