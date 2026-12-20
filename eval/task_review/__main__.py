"""Rebuild the task history and run the pinned public source with reviewed edits offline."""

import argparse
import json
from pathlib import Path

from .fixtures import HERE, calibrate, digest, load
from .policy import recover
from .replay import replay, totals

PINS = {
    "trial": "d0697ef3c801b622318c7cf5b3330fafad6312ff440e7e848db144370917d0ad",
    "supplement": "5699b68d34616f86483493e35ef1bfb5c9fbde46a4cd0617dc79f319961e6744",
}


def record(name="trial"):
    pin = PINS[name]
    raw = (HERE / (name + ".json")).read_text(encoding="utf-8")
    if digest(raw) != pin:
        raise ValueError(f"Unreviewed record: {name}")
    return json.loads(raw)


def verify(files, data):
    if calibrate(files) != data["calibration"]:
        raise ValueError("Upstream calibration changed")
    sessions = {r["job"]: r for r in data["report"]["sessions"]}
    answers = data["responses"]
    if set(sessions) != set(answers):
        raise ValueError("Mismatched responses")

    def exchange(job, model, prompt, options):
        expected = sessions[job]
        if model != expected["model"] or digest(prompt) != expected["request_sha256"]:
            raise ValueError(f"Changed model or request in {job}")
        return answers[job]

    report = replay(files, recover(), exchange)
    if report != data["report"] or dict(totals(report, answers)) != data["totals"]:
        raise ValueError("Task review replay diverged")
    return data["totals"]


def verify_followup(files, trial, supplement):
    from .followup import investigate
    from .upstream import evaluate, finished

    if evaluate(files, trial) != supplement["upstream"]:
        raise ValueError("Upstream tests diverged")

    def exchange(mode, model, prompt, options):
        row = supplement["followup"][mode]
        if row["model"] != model or row["request_sha256"] != digest(prompt):
            raise ValueError(f"Changed follow-up packet in {mode}")
        return supplement["responses"][mode]

    rows = investigate(files, finished(files, trial), exchange)
    if rows != supplement["followup"]:
        raise ValueError("Follow-up replay diverged")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("--supplement", action="store_true", help="Also run the separate upstream diagnostic")
    args = parser.parse_args()
    data = record()
    files = load(args.fixtures)
    results = verify(files, data)
    print(f"Verified {len(data['responses'])} sessions and {len(data['report']['audit'])} task reads.")
    print("Condition | chains | follow-ups | desk | repeated | sample | estimated text")
    for mode, r in results.items():
        print(mode, *(r[k] for k in ("chains", "stages", "desk", "repeat_desk", "sample", "text")), sep=" | ")
    if args.supplement:
        from .upstream import supplemental

        extra = record("supplement")
        files.update(supplemental(args.fixtures))
        rows = verify_followup(files, data, extra)
        print("Separate upstream checks and seventh visit")
        for mode, row in rows.items():
            print(mode, extra["upstream"]["json"][mode]["failed"], row["outcome"], row["visible"])
        evidence = rows["approved"]["evidence"]
        print("Old report withheld:", evidence["old_hidden"], "New report recovered:", evidence["new_recovered"])


if __name__ == "__main__":
    main()
