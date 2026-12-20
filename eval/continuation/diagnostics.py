"""Post-trial import sensitivity. Do not overwrite the frozen primary scores."""

from collections import Counter
from types import SimpleNamespace

from .protocol import ARMS
from .replay import edit, grade
from .upstream import TARGETS

# Two readings of "imported as subject" occurred in the responses. Bind the identical
# module under those names in the disposable interpreter. Do not change a submission.
PRELOAD = """import subject
"""
DOTENV = """import sys, types
dotenv = types.ModuleType("dotenv")
dotenv.parser = subject
sys.modules["dotenv"] = dotenv
sys.modules["dotenv.parser"] = subject
"""


def branches(files, trial):
    states = {}
    for row in trial["report"]["sessions"]:
        stage, key, arm = row["stage"], row["key"], row["arm"]
        if not stage:
            continue
        answer = trial["responses"][row["job"]]["answer"]
        current = states.get((key, arm), (files[key + "-base.py"], ""))
        source, module, action = edit(key, stage, *current, answer)
        states[key, arm] = (source, module)
        yield row, source, module, action


def authors(trial):
    return {r["key"]: SimpleNamespace(initial=r["choice"], test=trial["responses"][r["job"]]["answer"]["test"].strip()
                                      if r["admitted"] else None)
            for r in trial["report"]["sessions"] if not r["stage"]}


def imports(files, trial):
    by_key = authors(trial)
    rescued = []
    residual = {}
    failed = {arm: set() for arm in ARMS}
    for row, source, module, action in branches(files, trial):
        arm, key, stage, job = row["arm"], row["key"], row["stage"], row["job"]
        # The only additional bindings are in the downstream interpreter.
        prefix = PRELOAD + (DOTENV if key == "parser" else "")
        other = grade(files, key, stage, by_key[key], source, prefix + module, action)
        if not row["errors"] and other["errors"]:
            raise ValueError(f"Unexpected host regression at {job}")
        if row["errors"] and not other["errors"]:
            rescued.append(job)
        if other["errors"]:
            failed[arm].add(key)
            residual[job] = other["errors"]
    return {"host_only_recovery": rescued, "residual": residual,
            "complete": {arm: len(TARGETS) - len(failed[arm]) for arm in ARMS}}


def paired_costs(trial):
    """Exclude the entire project with invalid input/declined visits, from all four arms."""
    sessions = trial["report"]["sessions"]
    excluded = {r["key"] for r in sessions if r["job"] in trial["unusable"]}
    results = {}
    for arm in ARMS:
        rows = [r for r in sessions if r["arm"] in ("author", arm) and r["key"] not in excluded]
        counts = Counter(n for r in rows for n in r["probes"])
        results[arm] = {"visible": sum(sum(r["visible"].values()) for r in rows),
                        "owner_and_file": counts["desk"] + counts["file"],
                        "checks": sum(r.get("anchor_checks", 0) for r in rows)}
    return results
