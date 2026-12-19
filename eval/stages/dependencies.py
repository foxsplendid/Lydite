"""Post-trial diagnostic across every adjacent behavior, independent of the writers' selections."""

import argparse
from collections import Counter
import json
from pathlib import Path
import tempfile

from eval.history_transfer import call
from eval.repairs.source import canonical, write_tree
from lydite import store

from .cases import STORIES
from .memory import fact
from .source import run, snapshots

POLICIES = ("file", "entry", "calls", "calls_data")


def candidates(story, stage, observed, policy):
    result = []
    for key, item in observed.items():
        entry = fact(story, stage, key, canonical(item), observed, policy)
        if policy == "file":
            entry["anchors"] = [{"anchor_kind": "file_blob", "rel_path": entry["anchors"][0]["rel_path"]}]
        if policy == "calls_data" and story.name == "sqlparse":
            entry["anchors"].append({"anchor_kind": "file_blob", "rel_path": "sqlparse/keywords.py"})
        result.append(entry)
    return result


def decisions(story, stage, before, after, observed, policy):
    with tempfile.TemporaryDirectory(prefix="stage-probes-") as tmp:
        home, repo = Path(tmp) / "db", Path(tmp) / "repo"
        write_tree(repo, before)
        store.init_store(home)
        store.register_project(home, "stages", repo)
        output = call(home, "fold_context", {
            "project": "stages", "task_id": "all", "fold_key": "old", "session": "replay",
            "boundary_kind": "budget_watermark", "summary": story.topic,
            "candidate_entries": candidates(story, stage, observed, policy),
        })["structuredContent"]
        ids = [entry["id"] for entry in output["proposed_entries"]]
        write_tree(repo, after)
        plan = call(home, "plan_fold", {
            "project": "stages", "retained_ids": ids, "candidate_entries": [], "capacity": len(ids),
        })["structuredContent"]
        if [r["id"] for r in plan["prior"]] != ids or any(
                r["reason"] not in ("retained", "anchor_changed") for r in plan["prior"]):
            raise ValueError("Unexpected evidence decision")
        return {k for k, r in zip(observed, plan["prior"], strict=True) if r["reason"] == "retained"}


def diagnose(root):
    rows = []
    totals = {p: Counter() for p in POLICIES}
    for story in STORIES:
        trees = snapshots(root, story)
        old = trees[story.prefix]
        observed = run(story, old, "probes")
        for stage, revision in enumerate(story.bases):
            current = trees[revision]
            kept = {p: decisions(story, stage, old, current, observed, p) for p in POLICIES}
            actual = run(story, current, "probes")
            changed = {k for k in observed if observed[k]["outcome"] != actual[k]["outcome"]}
            stable = set(observed) - changed
            for p, visible in kept.items():
                totals[p].update(accurate=len(visible & stable), obsolete=len(visible & changed),
                                 blocked_accurate=len(stable - visible), blocked_obsolete=len(changed - visible))
            rows.append({"repo": story.repo, "stage": stage + 1, "changed": sorted(changed),
                         "kept": {p: sorted(visible) for p, visible in kept.items()}})
            old, observed = current, actual
    return {"totals": totals, "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    print(json.dumps(diagnose(parser.parse_args().repos), indent=2, sort_keys=True))
