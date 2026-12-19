"""Run from the checkout root with python -B -m eval.stages."""

import argparse
import json
from pathlib import Path

from .cases import STORIES
from .replay import replay
from .sessions import collect
from .source import controls, snapshots


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    phases = {"scouts": 0, "first": 1, "second": 2, "collect": None}
    parser.add_argument("stage", choices=("check", *phases, "replay"))
    parser.add_argument("repos", type=Path, help="Local bare Git mirrors")
    parser.add_argument("--sessions", type=Path, help="Disposable task directory outside this checkout")
    parser.add_argument("--full", action="store_true", help="Include per-session diagnostics")
    args = parser.parse_args()
    if args.stage in phases:
        if args.sessions is None:
            parser.error("--sessions is required for live tasks")
        report = collect(args.repos, args.sessions, phases[args.stage])
        if report is None:
            return
    elif args.stage == "check":
        report = {story.name: controls(story, snapshots(args.repos, story)) for story in STORIES}
    else:
        report = replay(args.repos)
        if not args.full:
            report = {k: v for k, v in report.items() if k not in ("scouts", "rows")}
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
