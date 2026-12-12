"""Replay a recorded transfer or run the isolated handoff protocol one stage at a time."""

import argparse
import json
from pathlib import Path
import sys

from .cases import RELEASES
from .experiment import (
    CONDITIONS, capture, digest, freeze, memory_text, observe, prompt, protocol_digest, recheck, select, writer_prompt,
)
from .scoring import replay


def _json(text):
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate field {key!r}")
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=unique)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("first", "second", "freeze", "read", "replay"))
    parser.add_argument("wheels", type=Path, nargs="+", help="Pinned pip wheel paths in release order")
    parser.add_argument("--condition", choices=CONDITIONS)
    parser.add_argument("--trial", type=Path, default=Path(__file__).with_name("trial.json"))
    args = parser.parse_args()
    count = {"first": 1, "second": 2, "freeze": 2, "read": 3, "replay": 3}[args.stage]
    if len(args.wheels) != count:
        parser.error(f"Pass wheel paths for {', '.join(RELEASES[:count])}")
    if args.stage == "first":
        sys.stdout.write(writer_prompt(observe(args.wheels[0], 0)))
        return
    if args.stage == "second":
        selected = select(observe(args.wheels[0], 0), _json(sys.stdin.read()))
        notes = capture(args.wheels[0], 0, selected)
        sys.stdout.write(writer_prompt(observe(args.wheels[1], 1), {k: v["supported"] for k, v in notes.items()}))
        return
    if args.stage == "freeze":
        decisions = _json(sys.stdin.read())
        asset = freeze(*args.wheels, decisions)
        result = {"decisions": decisions, "asset_sha256": digest(asset),
                  "writer_prompt_hashes": asset["writer_prompt_hashes"]}
    elif args.stage == "read":
        frozen = _json(sys.stdin.read())
        asset = freeze(*args.wheels[:2], frozen["decisions"])
        if digest(asset) != frozen["asset_sha256"] or asset["writer_prompt_hashes"] != frozen["writer_prompt_hashes"]:
            parser.error("Frozen asset mismatch")
        checks = recheck(asset, args.wheels[2])
        packets = {c: prompt(memory_text(asset, checks, c)) for c in CONDITIONS}
        if args.condition:
            sys.stdout.write(packets[args.condition])
            return
        result = {**frozen, "protocol_sha256": protocol_digest(),
                  "primary_protocol_sha256": protocol_digest(primary_only=True),
                  "prompts": {c: digest(p) for c, p in packets.items()}, "readers": {}}
    else:
        result = replay(args.wheels, _json(args.trial.read_text(encoding="utf-8")))
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
