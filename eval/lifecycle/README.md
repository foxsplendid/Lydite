# Which earlier project agreements survive a handoff?

**Draft recovery found five of five current agreements. Readers passed three of eight complete chains with those drafts, the same as cold start.** A chronological history of the short agreements passed all eight. The [predefined success criterion](plan.md) was missed. The downstream agreements are constructed, and an active agreement deliberately changes a visible default in five tasks.

## What ran

The [manifest](fixtures.json) pins eight public fixes and their first parents. We checked both versions of each module. All 14 defect checks failed on the parents, all 25 preservation checks passed, and the fixes passed 39/39. A fresh model edited the faulty routine for each project. Its actual patch went to every second-stage reader. All eight repairs passed before the handoff.

| Public fix | Upstream behavior under test | New downstream task | Agreement |
| --- | --- | --- | --- |
| [inflection](https://github.com/jpvanhal/inflection/commit/f06593039c0675f8c44b7981ffe0d707062e29ae) | Empty lower camel case | Field names and empty fallback | Replaced |
| [psutil](https://github.com/giampaolo/psutil/commit/5b2f5ed1de23f38f4f877fcb7d26074b3a954a48) | Carry rounded units | Binary size suffixes | Replaced |
| [tqdm](https://github.com/tqdm/tqdm/commit/9bcd04b3ba730c8bceb3c39d84850457660632fc) | Negative intervals | Display signs | Active |
| [gpxpy](https://github.com/tkrajina/gpxpy/commit/2ca1f600e45d07055ff25944247d6973599f160e) | Preserve elevation | Missing elevation policy | Replaced |
| [python-json-pointer](https://github.com/stefankoegl/python-json-pointer/commit/a52a5ff494cd2e5fdaf07f17810f35bca940fa27) | Reflected equality | List comparison | Replaced |
| [icecream](https://github.com/gruns/icecream/commit/f9772583e0a950a1660b9977b3f0cac9d1ef3ac3) | Empty formatter output | Blank-line placeholder | Withdrawn |
| [records](https://github.com/kennethreitz/records/commit/a1ebddef8a9e8c19771a2544fdd0da6a7f3dd3ca) | Rethrow after rollback | Temporary error suppression | Completed |
| [glom](https://github.com/mahmoud/glom/commit/6fd41340f30519ddc64a546ad2703dfe53f12356) | End of path bounds | Missing index behavior | No prior agreement |

[Cases](cases.py) separate the repair request from the follow-up adapter. The [scorer](checks.py) runs selected real Python definitions with each generated adapter. [Object checks](objects.py) use the upstream methods with limited stand-ins for the database, glom operation container and debugger configuration. The 27 adapter checks were designed for this experiment. No packages were installed or complete upstream suites run. The task is bounded maintenance with a new integration module. Readers did not navigate a repository.

Four fresh writer sessions and 16 fresh reader sessions each handled two unrelated tasks. GPT-6.3 Astra wrote inflection, records, tqdm and gpxpy. GPT-6.2 Sol wrote the others. Each project switched models once, with the same reader model in every condition and medium reasoning throughout. Each session was instructed to read a single packet. Isolation relied on instructions. No submitted responses were regenerated. The [protocol](protocol.py), policies, scored cases and tests were frozen before collecting [responses and results](trial.json).

The host sends literal requirement files and explicit changes through `fold_context`. Each call and each `resume_task` read uses a fresh stdio server with a temporary per-project store. The host knows the event and prior ID at write time. It supplies no IDs or answers when reading. The writer sees the whole agreement history, even in the shared cold baseline. A reader gets either no historical notes, the writer's summary, a chronological list of the agreements and updates, or recovered drafts. Histories fit within 600 estimated tokens and four records per task.

## Primary trial

| Reader | All stages | Active agreements | No active agreement | Old text shown verbatim | Reader text | Including writers |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold | 3/8 | 0/5 | 3/3 | 0/6 | 3,903 | 8,752 |
| Writer summary | 5/8 | 2/5 | 3/3 | 0/6 | 4,494 | 9,343 |
| Complete agreement history | 8/8 | 5/5 | 3/3 | 6/6 | 4,430 | 9,279 |
| Recovered drafts | 3/8 | 0/5 | 3/3 | 0/6 | 4,313 | 9,162 |

All ordinary adapter checks passed. Every missed case involved an active agreement. The five recovered drafts were visible in the packets, but all five resulting adapters followed the stated defaults. The chronological baseline included clear replacement or closure labels. Showing an old statement alongside its correction does not imply following the old statement. The small histories make this a strong, inexpensive baseline.

The earlier reader at `7c45cb2` returned 1/5 active agreements in a separate read of the same stores. It withheld all four linked replacements. The new reader returned 5/5 and abstained for all three inactive cases. This is a retrieval comparison only. No extra model outcomes are attributed to the old reader. A [regression](../../tests/test_lifecycle_pilot.py) also checks the earlier Colorama deferral after an explicit completion record, leaving the source issue intact.

Text totals use Lydite's estimate for each complete packet and canonical JSON response. All conditions share 4,849 writer tokens. The local host separately sent 22 checkpoint requests totaling 2,806 estimated payload tokens. The two-task packets create dependence within pairs. The figures exclude reasoning, system instructions, review effort, tool traffic, latency and billing.

## Follow-up on the same tasks

After seeing the primary results we ran a [separate diagnostic](diagnostic.py) with eight more fresh sessions. It reused the repaired sources, adapter tests, model assignments and recovered JSON lines. We varied the status line between pending review and approved for this integration. Only disposable fixtures underwent simulated approval. The host applied the existing confirmation operation, then verified the ID, text, trust flags and live evidence through confirmed search. No real memory or default review policy changed.

| Status in the packet | Chains passed | Active agreements | Reader text |
| --- | ---: | ---: | ---: |
| Pending review | 3/8 | 0/5 | 4,303 |
| Simulated approval | 8/8 | 5/5 | 4,457 |

This [follow-up record](diagnostic.json) supports testing review status on fresh cases. The reader saw the label and content, with no access to the store or an independent way to authenticate that label. The measured effect could reflect wording, model variation or the test design. Simulated approval matched the complete-history baseline and added review work. There is no demonstrated overall advantage or evidence to justify automatic approval. A new test should include independently reviewed requirements, later invalidation, conflicting authority and a way to request clarification.

## Reproduce

Use Python 3.11 or 3.12 in a trusted checkout. Supply the 16 public modules listed in [fixtures.json](fixtures.json). This optional preparation step writes verified copies to a new temporary directory.

```sh
export LIFECYCLE_FIXTURES="$(mktemp -d)"
python -BS - <<'PY'
import hashlib, json, os, pathlib, urllib.request
root = pathlib.Path(os.environ["LIFECYCLE_FIXTURES"])
for key, item in json.loads(pathlib.Path("eval/lifecycle/fixtures.json").read_text()).items():
    for version in ("base", "fix"):
        url = f"https://raw.githubusercontent.com/{item['repo']}/{item[version]}/{item['path']}"
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != item[version + "_sha256"]:
            raise ValueError(key)
        with (root / f"{key}.{version}.py").open("xb") as f:
            f.write(data)
PY
```

The replay is offline. It verifies fixture and recorded-answer hashes before executing reviewed source, checks every packet digest and compares the complete ledgers. Use trusted inputs only. No new generation is performed.

```sh
python -BS -m eval.lifecycle "$LIFECYCLE_FIXTURES"
```

Expected final line is `Reproduced all 28 packets and 56 submissions.` The 56 submissions cover eight projects.
