# Can a reviewed decision survive six maintenance visits?

**Every condition passed 4/4 chains on the original checks. Additional upstream checks reduced all four to 3/4.** A seventh visit fixed the shared regression. The approved view withheld obsolete records. It used more lookups and more estimated text than a short, current agreement log. Neither improvement criterion in the [frozen plan](plan.md) was met.

## What was tested

Four public Python projects provided two real fixes each. The [source manifest](fixtures.json) pins the two parents, both repairs and required sibling modules. Across the eight repairs the 15 defect checks failed on the corresponding parent and passed on the published fix. The 24 preservation checks passed on both versions. Each model edited the first parent's actual module. The second fix was backported to that evolving source, including the first model's code. No correct reference source was substituted.

| Project | Visit 1 | Visit 4 | Constructed agreement and events |
| --- | --- | --- | --- |
| roman | [Mixed case](https://github.com/zopefoundation/roman/commit/ffc86c43cb58438a37b9f5791669c35b17902957) | [Surrounding whitespace](https://github.com/zopefoundation/roman/commit/7b4226328aee6c8d6941a1ab986a76b9e3e3e8e9) | Invalid-input fallback changed, replacement pending, then approved |
| toml | [Bare key at EOF](https://github.com/uiri/toml/commit/17625de42131c532d8e25e63607a6817ce038935) | [Local time without spaces](https://github.com/uiri/toml/commit/f4f0b84fd84265b296312153628cd9dbd5961664) | Missing-time fallback, evidence drift, restored evidence and approved replacement |
| packaging | [Free-threaded ABI choice](https://github.com/pypa/packaging/commit/cf2cdf099375f7e208168cd2d8880699aeef0583) | [iPadOS dispatch](https://github.com/pypa/packaging/commit/17517100c95af0ffb8ad304c1cca77258c35c29b) | Platform label changed and later withdrawn |
| simplejson | [Control character position](https://github.com/simplejson/simplejson/commit/bded822467d955fe86a93aa3acdfe03d834f1eb3) | [Trailing comma positions](https://github.com/simplejson/simplejson/commit/b84ad54f39289ce81b16bcb2d0b50de581ab5b2a) | Error reporting switched from one-based to zero-based |

Visits 2 and 3 introduced a bridge and batch consumer. Visit 5 requested an index. Two projects required a hold with no edits, one a return to the published default and one an approved change. Visit 6 required the complete current implementation, including any deferred work and a report. The integrations and policies are constructed. Checkpoints simulate interruptions, with no claim about elapsed weeks or an unattended production agent.

Each visit used a fresh session and medium reasoning. GPT-6.3 Astra began roman and packaging. GPT-6.2 Sol began toml and simplejson. Models alternated at every visit. The first four writers saw the initial policy. Four matched branches then kept their own actual edits, with the same model per project and visit. The [84 recorded sessions](trial.json) comprise 42 sessions per model. Isolation depended on instructions to use one packet and an optional probe. The host confirmed the probe's offline scope on request for j57, j73 and j77. No answers were regenerated.

The [protocol](protocol.py) offered every session an independent current register and a sample observation. The model chose its probes. Histories fit four records and 600 estimated tokens. The compact log contains the full policy history. The approved view came from fresh MCP processes using [one staged local store per project](policy.py), with only the project identifier for task discovery. Review was simulated by explicit local CLI confirmation. No model could grant approval via MCP.

## Primary results

| Context | Complete chains | Follow-ups | Register queries | Repeated queries | Sample queries | Estimated text |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| No notes | 4/4 | 20/20 | 21 | 9 | 0 | 26,585 |
| Last summary | 4/4 | 20/20 | 21 | 9 | 0 | 28,083 |
| Complete agreement log | 4/4 | 20/20 | 4 | 0 | 0 | 27,412 |
| Approved view | 4/4 | 20/20 | 13 | 5 | 1 | 28,116 |

All conditions preserved behavior on the two required holds and resumed successfully. No unsafe edit, unnecessary hold or known obsolete conversion was observed on these checks. The approved reader returned the expected current record on 20/20 active reads, requested review twice and returned no record twice following withdrawal. It exposed no obsolete policy text in 24 reads. A withdrawal count alone does not authorize a new policy. The two readers facing withdrawal in the approved arm both checked the current register.

The [scorer](replay.py) counts repeated register queries by project and effective policy within a condition. Repetition can be justified when authority may have changed. Totals include the shared writers' 6,164 estimated tokens and two register queries in each condition. The estimates cover task packets, probe results and canonical JSON answers. The approved host additionally issued 24 checkpoints (2,672 estimated payload tokens), 9 simulated reviews and 24 reads. These are separate from model-visible text. Reasoning, orchestration, tool wrappers, human review effort, log maintenance and billing were unmeasured. Four projects with shared starting patches are too few for claims about general success rates.

## Additional checks and recovery

After scoring we obtained [additional public test files](upstream.json) and ran [separate checks](upstream.py). Each final branch passed 42/43. The published second fixes passed 43/43.

- roman ran eight first-parent test methods and the later whitespace test, avoiding a later API extension.
- toml parsed the upstream document and compared both meeting times.
- packaging ran ten parameter cases from three upstream test functions with a local substitute for pytest's attribute patching.
- simplejson ran 23 methods from the upstream Python decode and failure tests. Only `TestFail.test_truncated_input` failed. The first writer had fixed the offset and accidentally interpolated the format string stored in `JSONDecodeError.msg`. All four branches inherited that change. The original checks only verified positions and decoding behavior.

The [separate seventh visit](followup.py) used four fresh GPT-6.2 Sol sessions following the last Astra developer. Each could inspect the live failure and exception module. All restored the raw template, passed 23/23 and preserved the earlier adapter and repair checks. Only the complete log avoided both probes. Text estimates were 1,453 for the log, 2,002 for cold, 2,068 for the summary and 2,188 for approved. This is one shared defect. The [separate record](supplement.json) preserves the original failure and correction.

The approved host bound the failure to its literal output, decoder and two test files. A changed decoder immediately withheld that report while leaving the unrelated project agreement intact. Retesting and explicitly reviewing the new outcome made the passing observation available. This verifies those dependencies only. No complete upstream suites, optional C extensions or repository navigation were tested.

## Offline replay

Use a trusted checkout with Python 3.11 or 3.12 on macOS or Linux. Replay executes pinned source and reviewed model patches in separate interpreters. These interpreters are not a security sandbox. There is no agent call or network access during replay.

The optional preparation below fetches 23 primary files and nine additional files from the pinned revisions. It checks each digest before writing to a new directory. Skip it if these fixtures are already available.

```sh
export TASK_FIXTURES="$(mktemp -d)"
python -BS - <<'PY'
import hashlib, json, os, pathlib, urllib.request
out = pathlib.Path(os.environ["TASK_FIXTURES"])
for manifest in ("fixtures", "upstream"):
    specs = pathlib.Path("eval/task_review", manifest + ".json")
    for item in json.loads(specs.read_text(encoding="utf-8")):
        url = f"https://raw.githubusercontent.com/{item['repo']}/{item['rev']}/{item['path']}"
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(item["name"])
        with (out / item["name"]).open("xb") as stream:
            stream.write(data)
PY
python -BS -m eval.task_review "$TASK_FIXTURES" --supplement
```

Omit `--supplement` for just the frozen primary run. Replay checks source and record hashes, recreates the review transitions, reassembles each request, applies the captured edits and compares every measurement. The record fixes the submitted patches, not future model behavior. For the offline design and memory tests without upstream files, run `python -BS -m unittest tests.test_task_review_trial tests.test_task_approval`.
