"""Replay the pinned five-visit trial in fresh local stores with no model access."""

import argparse
import json
from pathlib import Path
import tempfile

from .diagnostics import imports, paired_costs
from .protocol import digest, excerpt
from .release import investigate
from .replay import replay, totals
from .upstream import HERE, load

TRIAL = "b555d11c98e514409736b4eabed0e14dab46b11b072c7d43f1620c0030badc10"
EXPANDED = "17d6b6297863145cc60aa52e00ebd2723194bbb1ce350cc73ab73059392aca77"
RELEASE = "1fb8e3a19bc4437509aab0f86fb133b7ce76396c3cd92fe5c28efda9d896b108"


def record(filename, expected):
    raw = (HERE / filename).read_text(encoding="utf-8")
    if digest(raw) != expected:
        raise ValueError(f"Unreviewed artifact: {filename}")
    data = json.loads(raw)
    for name, sha in data["frozen"].items():
        if digest((HERE / name).read_text(encoding="utf-8")) != sha:
            raise ValueError(f"Changed experiment file: {name}")
    return data


def primary(files):
    # Keep only line edits to upstream code. Reconstruct and authenticate the
    # original complete submissions before executing or counting their text.
    data = record("trial.json", TRIAL)
    for row in data["report"]["sessions"]:
        if row["stage"] == 2 and row["action"] == "edit":
            answer = data["responses"][row["job"]]["answer"]
            key = row["key"]
            lines = excerpt(key, files[key + "-base.py"]).splitlines(keepends=True)
            for start, end, replacement in reversed(answer.pop("changes")):
                lines[start:end] = [replacement]
            answer["code"] = "".join(lines)
    if digest(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n") != EXPANDED:
        raise ValueError("Reconstructed submissions differ from the audited originals")
    return data


def verify(files, trial):
    with tempfile.TemporaryDirectory(prefix="verified-continuation-") as folder:
        actual = replay(files, Path(folder), lambda batch: trial["responses"])
    if (actual != trial["report"] or totals(actual) != trial["totals"]
            or {r["job"] for r in actual["sessions"]} != set(trial["responses"])):
        raise ValueError("Primary replay diverged")
    return trial["totals"]


def verify_release(files, trial):
    archive = record("release.json", RELEASE)
    with tempfile.TemporaryDirectory(prefix="release-handoff-") as folder:
        actual = investigate(files, trial, Path(folder), lambda batch: archive["responses"])
    if actual != archive["report"] or set(actual) != set(archive["responses"]):
        raise ValueError("Release follow-up diverged")
    rows = list(actual.values())
    return {"successful_handoffs": sum(r["success"] for r in rows),
            "passing_after": sum(not r["after"]["errors"] for r in rows),
            "repaired": sum(bool(r["before"]["errors"]) and not r["after"]["errors"] for r in rows),
            "preserved": sum(not r["before"]["errors"] and not r["changed"] for r in rows),
            "stale_reports_blocked": sum(r["changed"] and r["post_edit"] == "needs_review" for r in rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("--diagnose", action="store_true", help="Also check import and missing-data sensitivity")
    parser.add_argument("--release", action="store_true", help="Rebuild and verify the separate release visit")
    args = parser.parse_args()
    files = load(args.fixtures)
    trial = primary(files)
    results = verify(files, trial)
    print("arm | chains | final | repairs | visits | desk | file | memory checks | estimated text")
    for arm, row in results.items():
        print(arm, *(row[k] for k in ("complete", "final", "repair", "visits", "desk", "file",
                                      "anchor_checks", "visible_tokens")), sep=" | ")
    if args.diagnose:
        print("Separate import sensitivity", json.dumps(imports(files, trial), sort_keys=True))
        print("Three-project costs", json.dumps(paired_costs(trial), sort_keys=True))
    if args.release:
        print("Release follow-up", json.dumps(verify_release(files, trial), sort_keys=True))


if __name__ == "__main__":
    main()
