"""Offline replay of reviewed responses only. Run from a trusted checkout."""

import argparse
import json
from pathlib import Path

from .diagnostic import diagnostic
from .protocol import HERE, MODES, digest, sources
from .replay import replay

RECORDS = {
    "trial": "c0a08a2e42b0b56b016f7093bd6a60a8a9951ef0f67b62362c30cfc3acaa82cb",
    "diagnostic": "5695d2135708a60a6e370131334ad476e11fdec62eb9c66c3e41fc07188bc766",
}


def record(name):
    raw = (HERE / (name + ".json")).read_text(encoding="utf-8")
    if digest(raw) != RECORDS[name]:
        raise ValueError(f"Unreviewed record: {name}")
    return json.loads(raw)


def exchange(data, sessions):
    expected = {row["job"]: row for row in sessions}

    def respond(job, model, prompt):
        row = expected[job]
        if row["prompt_sha256"] != digest(prompt) or row["model"] != model:
            raise ValueError(f"Packet mismatch: {job}")
        return data["answers"][job]

    return respond


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    args = parser.parse_args()
    trial = record("trial")
    followup = record("diagnostic")
    files = sources(args.fixtures)
    report = replay(files, exchange(trial, trial["report"]["sessions"]))
    if json.loads(json.dumps(report)) != trial["report"]:
        raise ValueError("Primary record diverged")
    extra = diagnostic(files, trial, exchange(followup, followup["report"]))
    if extra != followup["report"]:
        raise ValueError("Diagnostic record diverged")
    print("Condition | Projects passing | Estimated packet and response tokens")
    for mode in ("writer", *MODES):
        rows = [r for r in report["sessions"] if r["mode"] == mode]
        passed = sum(item["pass"] for r in rows for item in r["tasks"].values())
        print(mode, passed, sum(r["visible"] for r in rows))
    print("Exploratory follow-up on the same projects")
    for mode in ("pending", "reviewed"):
        rows = [r for r in extra if r["mode"] == mode]
        passed = sum(not errors for r in rows for errors in r["failures"].values())
        print(mode, passed, sum(r["visible"] for r in rows))
    print("Reproduced all 28 packets and 56 submissions.")


if __name__ == "__main__":
    main()
