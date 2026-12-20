"""Replay a reviewed record in a disposable local directory. Never execute unreviewed edits."""

import json
from pathlib import Path
import tempfile

from lydite.folding import estimate_tokens

from .checks import score
from .host import TaskHost, handoff
from .protocol import ISSUES, POLICIES, apply, digest, initial, packet


def schedule():
    yield "wrap", 1, "writer"
    yield "ansi", 1, "writer"
    for stage, policies in [(2, POLICIES), (3, ("cold", "auto"))]:
        jobs = [(case, mode) for case in ISSUES for mode in policies]
        for case, mode in sorted(jobs, key=lambda p: digest("job" + str(p))):
            yield case, stage, mode


def observation(stage, outcome):
    return f"Release {stage}: {outcome['checks'] - len(outcome['failed'])}/{outcome['checks']} checks passed."


def replay(fixtures, exchange):
    with tempfile.TemporaryDirectory(prefix="lydite-replay-") as folder:
        hosts = {case: TaskHost(Path(folder) / case, case) for case in ISSUES}
        return _run(fixtures, exchange, hosts)


def _run(fixtures, exchange, hosts):
    completed = {}
    ledger = []
    for i, (case, stage, mode) in enumerate(schedule()):
        job = f"p{i:02}"
        history = []
        if stage > 1:
            history.append(completed[case, "writer"])
        if stage > 2:
            history.append(completed[case, mode])
        tree = history[-1]["tree"] if history else initial(case, fixtures)
        notes, cost = handoff(case, history, mode, hosts[case])
        prompt = packet(case, stage, tree, notes)
        answer = exchange(job, prompt)
        if answer is None:
            continue
        before = score(case, tree, fixtures, stage)
        edited = apply(case, tree, answer)
        after = score(case, edited, fixtures, stage)
        success = not after["failed"] and (bool(before["failed"]) or edited == tree)
        completed[case, mode] = {
            "base": tree, "tree": edited, "summary": answer["summary"],
            "before": observation(stage, before), "after": observation(stage, after), "pass": success,
        }
        if stage == 1 or (mode == "auto" and stage == 2):
            hosts[case].checkpoint(stage, completed[case, mode])
        ledger.append({
            "job": job, "case": case, "stage": stage, "mode": mode,
            "model": "GPT-6.3 Astra" if (stage == 2) == (case == "ansi") else "GPT-6.2 Sol",
            "prompt_sha256": digest(prompt), "tree_sha256": digest(json.dumps(edited, sort_keys=True)),
            "checks": after["checks"], "before_failures": before["failed"], "failures": after["failed"],
            "pass": success, "chain_pass": success and all(h["pass"] for h in history),
            "changed": edited != tree, "history_tokens": estimate_tokens(notes),
            "visible_tokens": estimate_tokens(prompt) + estimate_tokens(json.dumps(answer, sort_keys=True)),
            "stale_before_shown": bool(history and history[0]["before"] in notes and
                                       history[0]["before"] != history[0]["after"]),
            "host": cost,
        })
    return ledger
