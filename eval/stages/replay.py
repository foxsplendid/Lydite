"""Validate the reviewed trial, reconstruct exposure and test isolated edits."""

from collections import Counter
import json
from pathlib import Path
import subprocess

from eval.handoff.stats import paired
from eval.repairs.protocol import MEMORY_BUDGET, MODELS
from eval.repairs.source import canonical, digest
from lydite.folding import estimate_tokens

from .cases import STORIES
from .protocol import CONDITIONS, apply, schedule
from .sessions import protocol_digest, sessions
from .source import controls, run, snapshots

TRIAL = Path(__file__).with_name("trial.json")
REVIEWED = "8cd3f9722a273db2b62015394960ace29189bd5ea0b1e2f036787118a192181a"
REPLAY_PROTOCOL = "cb90c43e40a59525e7034053135ec1891d0df036ed855aaa0acb06e142111417"


def archive(path, checksum, protocol, expected_protocol, jobs):
    """Preserve the original collection digest and pin the audited replay code separately."""
    text = path.read_text(encoding="utf-8")
    if digest(text) != checksum:
        raise ValueError("Unreviewed trial")
    trial = json.loads(text)
    if (protocol() != expected_protocol or trial["effort"] != "medium"
            or trial["sessions"].keys() != jobs().keys()):
        raise ValueError("Wrong protocol or incomplete schedule")
    return trial["sessions"]


def reviewed():
    return archive(TRIAL, REVIEWED, protocol_digest, REPLAY_PROTOCOL, schedule)


def grade(story, files, row, expected):
    if row["edits"] == []:
        return {"passed": False, "status": "abstained"}
    try:
        updated = apply(story, files, row["ask"], row["edits"])
    except (ValueError, SyntaxError):
        return {"passed": False, "status": "invalid"}
    try:
        actual = run(story, updated, str(row["stage"]))
    except (RuntimeError, subprocess.TimeoutExpired):
        return {"passed": False, "status": "runtime_error"}
    if actual.keys() != expected.keys() or any(actual[k].keys() != expected[k].keys() for k in expected):
        raise ValueError("Incomplete test output")
    failed = [group + "." + name for group in expected for name in expected[group]
              if actual[group][name] is not True]
    changed = sum(updated[path] != files[path] for path in files)
    return {"passed": not failed, "status": "failed" if failed else "passed", "failed": failed,
            "edited_multiple_files": int(changed > 1)}


def usage(packet, row, notes):
    io = sum(estimate_tokens(batch) + estimate_tokens("\n".join(packet["menu"][k] for k in batch))
             for batch in row["ask"])
    amounts = {"input": estimate_tokens(packet["prompt"]), "output": estimate_tokens(row["answer"]),
               "tool_io": io}
    return {**amounts, "text": sum(amounts.values()), "memory": estimate_tokens(notes)}


def evidence_state(ref, past, menus, probes, policy):
    then, key = int(ref[0]), ref[1]
    if key.isdigit():
        old, new = probes[then][key], probes[-1][key]
        if old["outcome"] != new["outcome"]:
            return "outcome"
        return "route" if old["visited"] != new["visited"] else "same"
    if policy == "history":
        return "same" if menus[then][key] == menus[-1][key] else "body"
    line = past[then]["kept"][key].split(" | ", 1)[1]
    lines = [s.partition("|")[2].strip() for s in menus[-1][key].splitlines()
             if s.partition("|")[0].isdigit()]
    return "same" if line in lines else "line"


def demand(story, row, past, menus, probes):
    keys = "".join(row["ask"])
    latest = {k: i for i, previous in enumerate(past) for k in "".join(previous["ask"])}
    repeated = {k for k in keys if k in latest}
    same = {k for k in repeated if menus[latest[k]][k] == menus[-1][k]}
    observed = {k for k in keys if k.isalpha()}
    direct = {story.index[k][0] for k in observed}
    for k in keys:
        if k.isdigit():
            observed.update(probes[-1][k]["visited"])
    states = {ref: evidence_state(ref, past, menus, probes, row["policy"]) for ref in row["decisions"]}
    shown = {r for r, action in row["decisions"].items() if action != "anchor_changed"}
    stale = {r for r, state in states.items() if state != "same"}
    return {
        "requests": len(keys), "behaviors": sum(k.isdigit() for k in keys), "rounds": len(row["ask"]),
        "cross_module": int(len({story.index[k][0] for k in observed}) > 1),
        "read_multiple_files": int(len(direct) > 1),
        "unchanged": len(same), "changed": len(repeated - same), "new": len(keys) - len(repeated),
        "stale_shown": len(shown & stale), "accurate_shown": len(shown - stale),
        "obsolete_outcome": sum(states[r] == "outcome" for r in shown),
        "stale_unchecked": sum(r[1] not in keys for r in shown & stale),
        "accurate_blocked": len(set(states) - shown - stale), "stale_blocked": len(stale - shown),
        "evidence": states, "unchanged_keys": "".join(sorted(same)),
    }


def totals(rows):
    values = Counter()
    for row in rows:
        values["sessions"] += 1
        for key, value in row.items():
            if isinstance(value, int) and key != "budget":
                values[key] += value
    return dict(values)


def summary(rows):
    result = {}
    for model in MODELS:
        cohort = [r for r in rows if r["reader"] == model]
        result[model] = {p: totals([r for r in cohort if r["condition"] == p])
                         for p in (*CONDITIONS, "rolling")}
    return result


def coverage(rows, records, policies=CONDITIONS[1:]):
    """Compare cold requests with the same frozen checkpoint, including changing probe results."""
    groups = {(r["reader"], r["repo"], r["task"], r["condition"]): r for r in rows}
    result = {policy: {} for policy in policies}
    for (model, repo, task, policy), cold in groups.items():
        if policy != "cold":
            continue
        session = records[cold["id"]]
        edits = {edit[0] for edit in json.loads(session["answer"])["edits"]}
        for arm in result:
            treatment = groups[model, repo, task, arm]
            if cold["asset_sha256"] != treatment["asset_sha256"]:
                raise ValueError("Different checkpoint for matched request")
            for key in "".join(session["ask"]):
                if not key.isdigit() and key not in cold["unchanged_keys"]:
                    continue
                ref = next((r for r in treatment["evidence"] if r[1] == key), None)
                if not ref:
                    status = "absent"
                elif records[treatment["id"]]["decisions"][ref] == "anchor_changed":
                    status = "blocked"
                elif treatment["evidence"][ref] != "same":
                    status = "stale"
                else:
                    status = "shown"
                if key.isdigit():
                    result[arm].setdefault("all_probes", Counter())[status] += 1
                if key in cold["unchanged_keys"]:
                    kind = "probe" if key.isdigit() else ("edit" if key in edits else "inspect")
                    result[arm].setdefault(kind, Counter())[status] += 1
    return result


def replay(root):
    records = reviewed()
    writers, rows = [], []
    for i, story in enumerate(STORIES):
        trees = snapshots(root, story)
        expected = controls(story, trees)
        for session in sessions(i, trees, records=records):
            row = session.row
            stage = row["stage"]
            scores = {
                "id": row["id"], "repo": row["repo"], "reader": row["model"],
                "condition": row["policy"], "task": str(stage),
                **usage(session.packet, row, session.notes),
                **demand(story, row, session.past, session.menus, session.probes),
            }
            if not stage:
                writers.append(scores)
                continue
            base = trees[story.bases[stage - 1]]
            rows.append({
                **scores, "budget": MEMORY_BUDGET, "asset_sha256": digest(canonical(session.past)),
                "parents": [p["id"] for p in session.past], **grade(story, base, row, expected[stage - 1]),
            })
    comparisons = [("cold", p) for p in CONDITIONS[1:]] + [("saved", "calls"), ("entry", "calls")]
    return {
        "totals": summary(rows), "pairs": {f"{a}/{b}": paired(rows, a, b) for a, b in comparisons},
        "cost": {"scouts": totals(writers), "repairs": totals(rows), "all": totals(writers + rows)},
        "coverage": coverage(rows, records), "scouts": writers, "rows": rows,
    }
