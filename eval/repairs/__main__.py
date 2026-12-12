"""Run from the checkout root with python -B -m eval.repairs."""

import argparse
import json
from pathlib import Path
import warnings

from .cases import CASES
from .record import collect, rotate
from .replay import replay
from .sessions import readers, writers
from .source import controls, snapshots


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    stages = {"writers": writers, "readers": readers, "rotate": rotate}
    parser.add_argument("stage", choices=("check", *stages, "collect", "replay"))
    parser.add_argument("repos", type=Path, help="Directory of local, pinned bare repositories")
    parser.add_argument("--sessions", type=Path, help="Local task directory outside the checkout")
    parser.add_argument("--full", action="store_true", help="Include per-response detail in replay")
    args = parser.parse_args()
    if args.stage in (*stages, "collect") and args.sessions is None:
        parser.error("Pass --sessions for live sessions")
    # Some older public sources contain regex literals with unescaped backslashes.
    warnings.filterwarnings("ignore", message="invalid escape sequence", category=SyntaxWarning)
    if args.stage == "check":
        for case in CASES:
            data = controls(case, snapshots(args.repos, case))
            print(case.repo, {k: len(v) for k, v in data["before"].items()})
    elif args.stage in stages:
        stages[args.stage](args.repos, args.sessions)
    elif args.stage == "collect":
        print(json.dumps(collect(args.repos, args.sessions), indent=2, sort_keys=True))
    else:
        report = replay(args.repos)
        if not args.full:
            report = {k: report[k] for k in ("totals", "pairs", "coverage", "cost")}
        print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
