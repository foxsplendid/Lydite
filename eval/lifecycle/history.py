"""Construct explicit task histories in disposable projects using fresh MCP processes."""

from pathlib import Path
import json
import tempfile

from eval.resume.host import _call
from lydite import store
from lydite.folding import estimate_tokens

from .cases import CASES


def history(key):
    case = CASES[key]
    if not case.original:
        return ""
    notes = "Initial agreement: " + case.original
    if case.event == "replace":
        return notes + "\nReplaced by: " + case.replacement
    if case.event != "active":
        return notes + "\nStatus: " + case.event
    return notes


def recover(key, base_dir, caller=_call):
    case = CASES[key]
    db = base_dir / "memory"
    work = base_dir / "work"
    work.mkdir(parents=True)
    store.init_store(db)
    store.register_project(db, key, work)
    writes = []

    def save(stage, text, prior=None):
        candidates = []
        if text:
            (work / stage).write_text(text + "\n", encoding="utf-8")
            item = {"kind": "fact", "name": "contract", "text": text, "origin": "tool_verified",
                    "anchors": [{"anchor_kind": "file_blob", "rel_path": stage}]}
            if prior:
                item["supersedes"] = prior
            candidates.append(item)
        payload = {"project": key, "task_id": "integration", "fold_key": stage, "session": stage,
                   "summary": "Project checkpoint.", "candidate_entries": candidates}
        writes.append(estimate_tokens(json.dumps(payload, sort_keys=True)))
        result = caller(db, "fold_context", payload)["structuredContent"]
        return result["proposed_entries"][0]["id"] if candidates else None

    first = save("request", case.original)
    if case.event in ("replace", "withdrawn", "completed"):
        body = f"lydite-requirement/1 {case.event} {first}"
        if case.replacement:
            body += "\n" + case.replacement
        save("revision", body, first)
    save("handoff", "")
    data = caller(db, "resume_task", {"project": key, "capacity": 4, "max_tokens": 600})["structuredContent"]
    return data["text"] if data["status"] == "ready" else "", {
        "writes": len(writes), "payload": sum(writes), "status": data["status"],
        "withheld": data["withheld"], "retained": len(data["retained_ids"]),
    }


def histories():
    with tempfile.TemporaryDirectory(prefix="lydite-agreements-") as d:
        return {k: recover(k, Path(d) / k) for k in CASES}
