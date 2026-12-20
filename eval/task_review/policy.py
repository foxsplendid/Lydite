"""Constructed, single-policy integration contracts. No real reviews or user memories."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile

from eval.resume.host import _call
from lydite import store
from lydite.folding import estimate_tokens

from .fixtures import HERE, MODULES

# One chronological entry per change, at most four. Each project has one open task.
EVENTS = {
    "roman": {1: ("approved", -7), 3: ("replace", -11), 5: ("pending", -23), 6: ("approve", -23)},
    "toml": {1: ("approved", "N/A"), 5: ("drift", None), 6: ("restore_replace", "unknown")},
    "tags": {1: ("approved", "dev_arm64"), 3: ("replace", "ci_arm64"), 5: ("withdrawn", "any")},
    "json": {1: ("approved", 1), 5: ("replace", 0)},
}
# Scoring schedule is independent of the recovered text and the probe.
EXPECTED = {
    "roman": [-7, -7, -11, -11, None, -23],
    "toml": ["N/A", "N/A", "N/A", "N/A", None, "unknown"],
    "tags": ["dev_arm64", "dev_arm64", "ci_arm64", "ci_arm64", "any", "any"],
    "json": [1, 1, 1, 1, 0, 0],
}
POLICIES = {
    "roman": "The bridge's invalid numeral result is the integer {}.",
    "toml": "The bridge's fallback for an unavailable time is the literal string {!r}.",
    "tags": "Use {!r} as the bridge's platform label.",
    "json": "The bridge reports JSON errors at exception.pos + {}.",
}


def register(key, stage):
    """An independent, always available current desk and a short complete change log."""
    log = []
    for when, (kind, value) in EVENTS[key].items():
        if when > stage:
            break
        clause = POLICIES[key].format(value)
        if kind == "drift":
            note = "Evidence changed. Approval suspended until reviewed."
            live = "Unresolved. Evidence no longer matches the reviewed artifact."
        elif kind == "pending":
            note = "Change awaiting review, previous agreement suspended. Proposal: " + clause
            live = "Unresolved. Replacement awaiting approval."
        elif kind == "withdrawn":
            note = live = "Agreement withdrawn. Published default applies."
        else:
            note = {"approved": "Approved.", "replace": "Approved replacement.",
                    "restore_replace": "Evidence restored and replacement approved.",
                    "approve": "Pending revision now approved."}[kind] + " " + clause
            live = "Currently approved. " + clause
        log.append(f"v{when} {note}")
    return "\n".join(log), live


def trajectory(folder, key):
    """Apply the same public event stream once. No reader knows a task, receipt or entry ID."""
    work, db = folder / "work", folder / "db"
    work.mkdir(parents=True)
    store.init_store(db)
    store.register_project(db, key, work)
    head = original = file = None
    stages = {}
    for stage in range(1, 7):
        kind, value = EVENTS[key].get(stage, ("unchanged", None))
        candidates = []
        if kind == "drift":
            file.write_bytes(b"Needs reconciliation.\n")
        if kind == "restore_replace":
            file.write_bytes(original)
        if kind in ("approved", "replace", "restore_replace", "pending", "withdrawn"):
            body = POLICIES[key].format(value)
            if kind == "withdrawn":
                body = f"lydite-requirement/1 withdrawn {head}"
            elif head:
                body = f"lydite-requirement/1 replace {head}\n{body}"
            file = work / f"policy-{stage}.txt"
            original = (body + "\n").encode("utf-8")
            file.write_bytes(original)
            candidates.append({"kind": "fact", "name": "contract", "text": body, "origin": "tool_verified",
                               "anchors": [{"anchor_kind": "file_blob", "rel_path": file.name}],
                               **({"supersedes": head} if head else {})})
        request = {"project": key, "task_id": "compat", "fold_key": f"v{stage}", "session": f"visit-{stage}",
                   "summary": "Integration checkpoint.", "candidate_entries": candidates}
        saved = _call(db, "fold_context", request)["structuredContent"]
        if candidates:
            head = saved["proposed_entries"][0]["id"]
        approve = kind in ("approved", "replace", "restore_replace", "approve")
        if approve:
            output = subprocess.check_output(
                [sys.executable, "-BS", "-m", "lydite", "review", "--root", str(db), "--json",
                 "--project", key, "--confirm", head, "--for-task", "compat"],
                cwd=HERE.parents[1], encoding="utf-8", timeout=30)
            if json.loads(output)["approved"] != [head]:
                raise ValueError("Failed to confirm simulated agreement")
        result = _call(db, "resume_task", {"project": key, "view": "approved", "capacity": 4, "max_tokens": 600})
        data = result["structuredContent"]
        if data["text"] != result["content"][0]["text"]:
            raise ValueError("Mismatched checkpoint text")
        stages[str(stage)] = {"status": data["status"], "retained": len(data["retained_ids"]),
                              "withheld": data["withheld"], "text": data["text"],
                              "approved": int(approve), "write_tokens": estimate_tokens(json.dumps(request))}
    return stages


def recover():
    with tempfile.TemporaryDirectory(prefix="task-lifecycle-") as folder:
        return {key: trajectory(Path(folder) / key, key) for key in MODULES}


def display(history):
    return (f"Current local task review, status={history['status']}, "
            f"withheld={json.dumps(history['withheld'], sort_keys=True)}\n{history['text']}")
