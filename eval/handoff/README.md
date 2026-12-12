# Three-release handoff pilot

Can a reader repair a downstream keyword allowlist after a dependency upgrade using another session's observations? The two readers each got one fewer call right with the selected notes and function checks than with an empty history. A source-only script that could inspect the new definitions got **24/24**. The [runtime data check](#runtime-data-and-stale-failures) shows a different failure mode when even an unchanged function can produce a new result.

## Reproduce the recorded trial

Use a source checkout and local copies of the exact public pip wheels for 24.0, 26.2.2 and 26.3, respectively. Set `OLD`, `MID` and `TARGET` to their paths. [runtime.py](runtime.py) pins all three SHA-256 digests. The script never installs a wheel, fetches data or calls a model. It uses temporary stores and isolated Python workers. The recorded trial was replayed with Python 3.11.15 and 3.12.16 on macOS.

```sh
python -B -m eval.handoff replay "$OLD" "$MID" "$TARGET"
```

[trial.json](trial.json) records the writer choices, reader edits, trial order and input digests. Replay rebuilds the notes from the earlier releases, checks the asset, primary protocol, extended protocol and prompt digests, then grades the recorded answers. Digests detect changes relative to this record. They cannot independently authenticate a model session or reproduce sampling.

For a fresh run, isolate each participant from the repository and other sessions. Use the exact text printed by the following stages. Keep the resulting files in a separate scratch directory.

```sh
python -B -m eval.handoff first "$OLD"
# Save the first writer's answer in FIRST_JSON.
python -B -m eval.handoff second "$OLD" "$MID" < "$FIRST_JSON"
# Put the two writer answers in a JSON array in DECISIONS_JSON.
python -B -m eval.handoff freeze "$OLD" "$MID" < "$DECISIONS_JSON" > "$FROZEN_JSON"
python -B -m eval.handoff read "$OLD" "$MID" "$TARGET" < "$FROZEN_JSON" > "$TRIAL_JSON"
# Deliver just this command's output to one fresh reader. Repeat for each condition.
python -B -m eval.handoff read "$OLD" "$MID" "$TARGET" --condition symbol < "$FROZEN_JSON"
# Fill readers[model][condition] in TRIAL_JSON. Use null for an absent answer.
python -B -m eval.handoff replay "$OLD" "$MID" "$TARGET" --trial "$TRIAL_JSON"
```

## What was measured

- [The task](cases.py) covers four calls each from six libraries vendored in one pip release sequence. A reader edits a purpose-built adapter by returning a JSON allowlist of letters. Each letter forwards one specific keyword. The judge exercises actual functions with two unseen argument groups per call, 48 groups per answer. It checks both the original call and the forwarded keyword, including omissions that leave the return value unchanged. Model text never becomes executable code.
- A default-model writer first saw 24 observed results. A fresh writer saw the surviving notes and 12 new smoke checks. The host set both checkpoints and the writers could skip or select up to 12 observations each time. The first writer had one format correction with the selection preserved. The writers had no target observations. Two forced checkpoints limit what this measures about deciding when to write.
- [The experiment](experiment.py) uses MCP `fold_context` and `get_entry` to retain draft evidence. It verifies each selected file and function against the new source. Readers see a custom rendering of the observations and selected verdicts. Production continuation frames are tested separately below. There is no automatic promotion of drafts.
- GPT-6.3 Astra and GPT-6.2 Sol each received the same eight packets in separate sessions with medium reasoning effort, one response per condition. The operator supplied each session a single blinded task file to read. Earlier default-model setup runs are recorded separately and excluded. The first seven conditions share the original protocol digest. The eighth was added after inspecting those results.
- The cap was 600 estimated tokens of memory. The table reports memory and complete task text estimates from `lydite-conservative-v1`. The two writer prompts were estimated at 566 and 602 tokens. Replay reports output estimates too. These counts exclude host instructions, tool calls, reasoning and retries. Provider billing and actual compute were unavailable.

| Condition | Memory supplied | Memory / full input | Astra / 24 | Sol / 24 |
| --- | --- | ---: | ---: | ---: |
| `cold` | None | 0 / 571 | 22 | 21 |
| `history` | All 36 observations in order | 570 / 1136 | 20 | 19 |
| `recent` | All 12 middle-release checks | 224 / 790 | 17 | 15 |
| `saved` | 12 writer-selected notes | 222 / 788 | 16 | 19 |
| `file` | Selected notes with file checks | 257 / 823 | 21 | 19 |
| `symbol` | Selected notes with function checks | 258 / 824 | 21 | 20 |
| `recent_symbol` | Middle-release checks with function checks | 261 / 827 | 21 | 22 |
| `valid_only` (exploratory) | Five selected notes with matching functions | 110 / 676 | 21 | 20 |

The raw Astra history answer includes one embedded ASCII space. The scorer removes ASCII spaces for grading and flags the format violation. All other answers met the letter format. Both readers got all 15 stable cases right under every condition. Every error occurred among the nine cases whose support changed since the latest observation. Both readers missed G (`parse_tag(limit)`) and L (`decode(display)`) in every condition.

## Where the information was lost

The writers retained 9 of 15 still-correct observations. Six were omitted. Three retained results became obsolete (A, F, Q). Of the other six changes, H, J and W had been dropped and G, L and M were never selected. Keeping only the middle batch retained 7 of 15 still-correct observations.

Using the full runtime results to audit hypothetical skips, reusing selected notes only on a matching file would require 23 fresh probes. Matching functions would require 19. Neither rule would reuse a stale result here. Both would reopen all three obsolete notes. These counts exclude the cost of verification itself.

Function checks improved over unverified selected notes by five calls for Astra and one for Sol. Against cold start each reader regressed on one call (−4.17 percentage points). [Paired analysis](stats.py) flips signs by vendored package, four calls per package. Only one package had a nonzero effect per reader for that comparison, giving a two-sided value of 1. The six groups share a release sequence and one answer per condition. Treat the calculation as a sensitivity check. It cannot establish an effect across independent repositories.

The direct AST comparator had privileged access to the current source. It resolved every allowlist decision on these fixtures. Prefer direct checks for such questions. This pilot uses hand-selected cases and restricted edits. Open-ended repairs, independently held-out repository histories, repetitions and end-to-end costs remain untested.

## Planning before a checkpoint

Run the separate [formation replay](formation.py) with the same three wheels.

```sh
python -B -m eval.handoff.formation "$OLD" "$MID" "$TARGET"
```

This follow-up uses real `plan_fold`, `fold_context` and `get_entry` calls. Each planning strategy keeps one temporary store across the first two releases. The first checkpoint considers 24 observations. The second receives only the surviving draft IDs and 12 fresh observations. Each selection is limited to 12. Both plans are frozen before the target is inspected. The model choices above remain unchanged.

| Selection | Slots at handoff / 12 | Still correct / 15 | Obsolete | Would reuse after function check | Would retest / 24 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Prior writer selections | 12 | 9 | 3 | 5 | 19 |
| Middle batch only | 12 | 7 | 5 | 5 | 19 |
| Planner with identical wording for repeat results | 7 | 4 | 3 | 3 | 21 |
| Planner with the measured release in each claim | 12 | 7 | 5 | 5 | 19 |

All 12 previously selected function anchors changed at the middle release. Five fresh probes (A, E, G, I, K) returned the same answer as before. Reusing their exact text would find earlier draft IDs whose evidence had drifted. The planner reported `needs_new_evidence`. Stating the actual release in the fresh observation kept all five new measurements distinct from the old evidence.

The versioned run matched the middle-batch control. It still retained two fewer correct observations than the original writer. No obsolete result passed function verification on this fixture. Reuse and retest counts are hypothetical skips audited against the full target run. Each plan has a slot cap, with no equal-token or reader performance claim. The prior writer and middle-batch controls used separate stores for their original captures.

## Runtime data and stale failures

A separate diagnostic uses trusted local CPython installations with standard library source files. Set the three variables below to the executable paths. The two transitions used Python 3.11.15, 3.12.16 and 3.15.2, reporting Unicode versions 14.0.0, 15.0.0 and 17.0.0. Run with a Python 3.11 or 3.12 host.

```sh
python -B -m eval.handoff.behavior "$PY311" "$PY312"
python -B -m eval.handoff.behavior "$PY312" "$PY315"
```

[behavior.py](behavior.py) tests eight fixed single-character inputs with `re.fullmatch(r"\w+", s)` and `string.capwords(s) != s`. It records only old negative observations as dead ends, samples the new runtime, replaces the temporary sources and reads real MCP `get_continuation_frame` results. Missing or duplicate dispositions fail the run. The 14 and 12 previous failures across the two transitions gave the following totals.

| Attached evidence | Changed, reopened / 8 | Stale blocks / 8 | Still valid, retained / 18 | Unnecessary retests / 18 |
| --- | ---: | ---: | ---: | ---: |
| File | 8 | 0 | 7 | 11 |
| Function | 0 | 8 | 18 | 0 |
| Function and Unicode version | 8 | 0 | 0 | 18 |
| Function and category of the input character | 8 | 0 | 14 | 4 |

Function structure matched even when the underlying behavior changed. The host explicitly refreshed a [runtime manifest](../../docs/USER_GUIDE.md#bind-runtime-dependencies) and supplied a `config_key` anchor. The whole Unicode version changed in both transitions, reopening every failure. In a follow-up, each failure was bound to its input character's category instead. This metadata came from `unicodedata.category`, independent of the two calls under test. Two unnecessary retries remained in each transition, all for `string.capwords`.

Lydite does not infer these dependencies. The [same-category counterexample](../../tests/test_handoff_behavior.py) demonstrates a missed behavior change when the category stays fixed. Use narrower keys only when they cover the dependency. Rerun relevant probes if the evidence is insufficient or unavailable. These deliberately chosen inputs illustrate a failure mode and cannot estimate its prevalence.
