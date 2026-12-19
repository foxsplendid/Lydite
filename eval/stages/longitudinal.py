"""Score only reviewed continuations, including genuinely resolved reports."""

from pathlib import Path

from eval.handoff.stats import paired
from eval.repairs.protocol import MEMORY_BUDGET
from .continuation import POLICIES, fingerprint, schedule, tasks
from .replay import archive, coverage, demand, grade, totals, usage

TRIAL = Path(__file__).with_name("continuation.json")
REVIEWED = "1f2f9f34daa235c9f8d4d27c0dbe74a154dec8e1f8ffe59993ee50cc3751b2fa"
REPLAY_PROTOCOL = "6668349dd0febc87d937111d110872ca036dc9f9f8dbd2f5c52b0155a5dcb44b"


def checked():
    return archive(TRIAL, REVIEWED, fingerprint, REPLAY_PROTOCOL, schedule)


def score(story, files, row, before, expected):
    necessary = before != expected
    if row["edits"] == []:
        return {"status": "missed" if necessary else "resolved", "passed": not necessary,
                "behavior_passed": not necessary, "correct_noop": int(not necessary)}
    outcome = grade(story, files, row, expected)
    if not necessary:
        return {**outcome, "status": "unnecessary", "passed": False, "behavior_passed": outcome["passed"]}
    return {**outcome, "behavior_passed": outcome["passed"]}


def replay(root):
    rows = []
    records = checked()
    for task in tasks(root, records=records):
        story, row = task.story, task.row
        rows.append({
            "id": row["id"], "repo": story.repo, "reader": row["model"], "task": "continuation",
            "condition": row["policy"], "asset_sha256": row["snapshot"], "budget": MEMORY_BUDGET,
            "rerun": len(row["fresh"]), "asked_again": sum(k in "".join(row["ask"]) for k in row["fresh"]),
            **usage(task.packet, row, task.notes),
            **demand(story, row, task.past, task.menus, task.probes),
            **score(story, task.files, row, task.before, task.expected),
        })
    return {"totals": {p: totals([r for r in rows if r["condition"] == p]) for p in POLICIES},
            "pairs": {p: paired(rows, "cold", p) for p in POLICIES[1:]},
            "coverage": coverage(rows, records, ("saved", "calls")), "cost": totals(rows), "rows": rows}
