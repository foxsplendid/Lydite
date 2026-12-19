"""Independent drafts for an observed test result and a host-authored maintenance task."""

from dataclasses import replace
from pathlib import Path
import tempfile

from eval.history_transfer import call
from eval.repairs.source import canonical, digest, write_tree
from lydite import store

from .protocol import label, menu, prompt


def recover(before, after, suite, paths, outcomes, *, earlier=None, current=None):
    """Keep a dated result and the exact earlier task text as independently verified drafts."""
    status = ", ".join(f"{k} {'passed' if ok else 'failed'}" for k, ok in outcomes.items())
    text = f"Prior upstream checks at {digest(canonical(before))[:12]}: {status}."
    facts = [("checks", text, paths, "Prior test evidence changed. Recheck if relevant.")]
    files = {**before, **suite}
    if earlier is not None:
        files["issue.txt"] = earlier
        facts.append(("prior-task", "Earlier task text: " + files["issue.txt"], ["issue.txt"],
                      "Prior task changed. Recheck if relevant."))
        after = {**after, "issue.txt": current}
    with tempfile.TemporaryDirectory(prefix="maintenance-") as tmp:
        home, repo = Path(tmp) / "db", Path(tmp) / "repo"
        write_tree(repo, files)
        store.init_store(home)
        store.register_project(home, "maintenance", repo)
        entries = [{"kind": "fact", "origin": "tool_verified", "name": name, "text": value,
                    "anchors": [{"rel_path": p, "anchor_kind": "file_blob"} for p in anchors]}
                   for name, value, anchors, _ in facts]
        output = call(home, "fold_context", {
            "project": "maintenance", "session": "writer", "task_id": "review", "fold_key": "tested",
            "summary": "Review maintenance results.", "boundary_kind": "budget_watermark", "candidate_entries": entries,
        })["structuredContent"]
        ids = [draft["id"] for draft in output["proposed_entries"]]
        write_tree(repo, after)
        plan = call(home, "plan_fold", {"project": "maintenance", "candidate_entries": [],
                                      "retained_ids": ids, "capacity": len(ids)})["structuredContent"]
        notes = []
        for key, row, (_, expected, _, cue) in zip(ids, plan["prior"], facts, strict=True):
            if row["id"] != key:
                raise ValueError("Mismatched draft")
            if row["reason"] == "anchor_changed" and key not in plan["retained_ids"]:
                notes.append(cue)
                continue
            if row["reason"] != "retained" or key not in plan["retained_ids"]:
                raise ValueError("Unexpected evidence decision")
            entry = call(home, "get_entry", {"id": key})["structuredContent"]["entry"]
            if entry["state"] != "draft" or entry["text"] != expected:
                raise ValueError("Unexpected test evidence")
            notes.append(entry["text"])
        return "\n".join(notes)


def review_packet(story, files, issue, notes, checks, outcomes, version):
    revision = digest(canonical(files))
    subject = replace(story, bases=(story.prefix, revision), issues=("", issue))
    bodies = menu(subject, files, {})
    text = prompt(subject, 2, notes).replace("(Python 3.12).", f"(content digest, Python {version}).")
    start = text.index("Available function bodies")
    end = text.index(label(subject, "A"))
    text = (text[:start] + "Available bodies (docstrings omitted) and current tests. Each test should pass.\n"
            + "\n".join(checks.values()) + "\n" + text[end:])
    text = text.replace("Use [] to abstain.", "Use [] if no change is needed.")
    for key, ok in outcomes.items():
        bodies[key] = checks[key] + (" => passed" if ok else " => failed")
    return {"prompt": text, "menu": bodies}
