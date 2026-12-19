"""Test lexical task selection and live draft checks against pinned public commit subjects."""

import argparse
import json
from pathlib import Path
import tempfile

from eval.history_transfer import call
from eval.repairs.source import _git, canonical, digest, write_tree
from lydite import store

from . import cache, nested
from .protocol import CAPACITY

CASES = (
    (nested, nested.RELEASE + nested.CONTRACT, nested.SECOND + nested.CONTRACT, nested.FIRST + nested.CONTRACT,
     "543fb04c47ba0a3a13a69144cf283177436529c9a96da47b23bcb08fe6b1136f"),
    (cache, cache.ISSUE, cache.TASKS["relevant"], cache.TASKS["other"],
     "969d8241f50b64785887a7a004d6bf9af4b5422d1b4bb1ad433b823eb667245d"),
)


def rank(query, target, issues):
    """Use anonymous file names and a fresh local store. No model or vector service."""
    with tempfile.TemporaryDirectory(prefix="stage-retrieval-") as tmp:
        repo, home = Path(tmp) / "repo", Path(tmp) / "db"
        write_tree(repo, {f"{i}.txt": text for i, text in enumerate(issues)})
        store.init_store(home)
        store.register_project(home, "study", repo)
        ids = []
        for start in range(0, len(issues), 20):
            entries = [{"kind": "fact", "name": f"item-{i}", "origin": "tool_verified",
                        "text": "Earlier task text: " + text,
                        "anchors": [{"anchor_kind": "file_blob", "rel_path": f"{i}.txt"}]}
                       for i, text in enumerate(issues[start:start + 20], start)]
            out = call(home, "fold_context", {
                "project": "study", "task_id": "review", "session": "writer", "fold_key": f"set-{start}",
                "summary": "Prior issues.", "boundary_kind": "budget_watermark", "candidate_entries": entries,
            })["structuredContent"]
            ids.extend(item["id"] for item in out["proposed_entries"])
        if len(set(ids)) != len(issues) or store.search_entries(home, query, project="study", use_vectors=False):
            raise ValueError("Unexpected draft inventory")
        index = issues.index(target)
        wanted = ids[index]

        def search():
            hits = store.search_entries(home, query, project="study", states=["draft"], use_vectors=False)
            found = [hit["id"] for hit in hits]
            plan = call(home, "plan_fold", {
                "project": "study", "candidate_entries": [], "retained_ids": found, "capacity": CAPACITY,
            })["structuredContent"]
            return {"rank": found.index(wanted) + 1 if wanted in found else None,
                    "retained": wanted in plan["retained_ids"],
                    "reason": next((r["reason"] for r in plan["prior"] if r["id"] == wanted), "absent")}

        before = search()
        write_tree(repo, {f"{index}.txt": "An updated requirement."})
        after = search()
        if after["retained"] or after["reason"] not in ("anchor_changed", "absent"):
            raise ValueError("Changed requirement survived verification")
        return {"before": before, "after": after}


def diagnose(root):
    rows = []
    for module, query, target, other, checksum in CASES:
        repo = root / (module.STORY.name + ".git")
        subjects = _git(repo, "log", "--no-merges", "--max-count=510", "--format=%s",
                        module.FIX + "^").decode().splitlines()
        if digest(canonical(subjects)) != checksum:
            raise ValueError("Unexpected distractor pool")
        for size in (2, 32, 128, 512):
            choices = [target, other, *subjects[:size - 2]]
            for reverse in (False, True):
                result = rank(query, target, choices[::-1] if reverse else choices)
                rows.append({"project": module.STORY.repo, "size": size, "reverse": reverse, **result})
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    print(json.dumps(diagnose(parser.parse_args().repos), indent=2, sort_keys=True))
