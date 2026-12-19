"""Score the reviewed counterexample study with cumulative upstream and hidden tests."""

from pathlib import Path

from .protocol import apply, parse
from .replay import archive, totals, usage
from .source import run
from .upstream import check
from .witness import jobs, packets, protocol

TRIAL = Path(__file__).with_name("witness.json")
REVIEWED = "d280d6e440a1c8e22685a3045f5c01c437861ae25ebbbe37af0f48dffa228874"
REPLAY_PROTOCOL = "32139169efafc0e63ad0b874c9ab5440b313a875c5b80753d7f7f4a51e23ce88"


def checked():
    return archive(TRIAL, REVIEWED, protocol, REPLAY_PROTOCOL, jobs)


def replay(root):
    records = checked()
    controls, rows = {}, []
    for num, claim, packet, story, files, suite, expected, notes in packets(root):
        row = records[num]
        if any(row[k] != v for k, v in claim.items()):
            raise ValueError("Mismatched failure study packet")
        state = row["state"]
        if state not in controls:
            controls[state] = check(story, files, suite)
            failures = sum(not v for v in controls[state].values())
            if failures != (4 if state == "open" else 0):
                raise ValueError("Failure controls changed")
        _, edits = parse(2, row["ask"], row["answer"], packet["menu"])
        result = apply(story, files, row["ask"], edits)
        after = check(story, result, suite) if edits else controls[state]
        if after.keys() != controls[state].keys():
            raise ValueError("Mismatched test inventory")
        hidden = run(story, result, "2") == expected
        passes = hidden and all(after.values())
        rows.append({
            "id": num, "state": state, "model": row["model"], "policy": row["policy"],
            "requests": sum(map(len, row["ask"])), "edited": bool(edits),
            "passed": passes and bool(edits) == (state == "open"),
            "behavior_passed": passes, "hidden_passed": hidden,
            "failures": [name for name, ok in after.items() if not ok],
            **usage(packet, row, notes),
        })
    return {"totals": totals(rows), "rows": rows}
