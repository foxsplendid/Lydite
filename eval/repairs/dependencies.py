"""Post-trial test of three host-selected evidence policies at real fix boundaries."""

import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from eval.history_transfer import call
from lydite import store

from .cases import CASES
from .source import _git, canonical, snapshots, write_tree

POLICIES = ("file", "entry", "adjacent")
CHANGES = {"click": "hidden", "toolz": "mapping", "python-semver": "derived"}


def trace(name: str, tree: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="repair-trace-") as temp:
        write_tree(Path(temp), tree)
        worker = Path(__file__).with_name("trace_calls.py").resolve()
        return json.loads(subprocess.check_output(
            [sys.executable, "-IBS", str(worker), name], cwd=temp, timeout=6,
            env={"HOME": temp, "TMPDIR": temp, "TZ": "UTC"}, stdin=subprocess.DEVNULL,
        ))


def evidence(sample: dict, policy: str) -> list[dict]:
    entry = sample["entry"]
    if entry not in sample["symbols"]:
        raise ValueError("The original probe did not exercise its entry point")
    if policy == "file":
        return [{"anchor_kind": "file_blob", "rel_path": entry[0]}]
    if policy not in ("entry", "adjacent"):
        raise ValueError("Unknown evidence policy")
    symbols = [entry] if policy == "entry" else sample["symbols"]
    return [{"anchor_kind": "symbol_ast", "rel_path": path, "selector": name.split(".")}
            for path, name in symbols]


def retain(case, trees: dict, samples: dict, policy: str) -> dict:
    # No result or trace from the fixed version may be used to choose evidence.
    with tempfile.TemporaryDirectory(prefix="repair-anchors-") as temp:
        home, repo = Path(temp) / "home", Path(temp) / "repo"
        write_tree(repo, trees[case.base])
        store.init_store(home)
        store.register_project(home, "repair", repo)
        facts = [{
            "kind": "fact", "origin": "tool_verified", "name": k,
            "text": f"{case.base[:12]} {k} => {canonical(s['result'])}", "anchors": evidence(s, policy),
        } for k, s in samples.items()]
        folded = call(home, "fold_context", {
            "project": "repair", "task_id": "observations", "fold_key": "before", "session": "writer",
            "boundary_kind": "budget_watermark", "summary": case.topic, "candidate_entries": facts,
        })["structuredContent"]
        ids = [item["id"] for item in folded["proposed_entries"]]
        write_tree(repo, trees[case.fix])
        plan = call(home, "plan_fold", {
            "project": "repair", "candidate_entries": [], "retained_ids": ids, "capacity": len(ids),
        })["structuredContent"]
        if [row["id"] for row in plan["prior"]] != ids:
            raise ValueError("Unexpected draft order")
        decisions = {k: row["reason"] for k, row in zip(samples, plan["prior"], strict=True)}
        if not set(decisions.values()) <= {"retained", "anchor_changed"}:
            raise ValueError("Inconclusive evidence check")
        return decisions


def diagnose(root: Path) -> dict:
    rows = []
    totals = {policy: Counter() for policy in POLICIES}
    for case in CASES:
        name = case.repo.split("/")[1]
        if name not in CHANGES:
            continue
        trees = snapshots(root, case)
        if name == "toolz":
            # The curried facade requires the package, unlike the isolated dicttoolz repair.
            git = root / "toolz.git"
            for rev in (case.base, case.fix):
                paths = _git(git, "ls-tree", "-r", "--name-only", rev, "--", "toolz").decode().splitlines()
                trees[rev] = {p: _git(git, "cat-file", "blob", f"{rev}:{p}").decode()
                              for p in paths if p.endswith(".py") and "tests" not in Path(p).parts}
        before = trace(name, trees[case.base])
        decisions = {k: retain(case, trees, before, k) for k in POLICIES}
        after = trace(name, trees[case.fix])
        if before.keys() != after.keys() or len(before) != 3:
            raise ValueError("Incomplete behavioral controls")
        for key, sample in before.items():
            new = after[key]["result"]
            changed = canonical(sample["result"]) != canonical(new)
            if changed != (key == CHANGES[name]):
                raise ValueError(f"Unexpected behavioral change for {name} {key}")
            row = {"repo": name, "probe": key, "before": sample, "after": new, "changed": changed}
            for policy in POLICIES:
                kept = decisions[policy][key] == "retained"
                if changed:
                    verdict = "stale_retained" if kept else "reopened"
                else:
                    verdict = "stable_retained" if kept else "unnecessary_recheck"
                row[policy] = verdict
                totals[policy][verdict] += 1
            rows.append(row)
    return {"totals": totals, "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    print(json.dumps(diagnose(parser.parse_args().repos), indent=2, sort_keys=True))
