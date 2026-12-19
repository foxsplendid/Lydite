"""A cooperative, single-session channel. Store requests and raw replies without executing edits."""

import json
from pathlib import Path
import re
import sys


def validate(batches, menu):
    if not isinstance(batches, list) or len(batches) > 3:
        raise ValueError("At most three batches")
    seen = set()
    for batch in batches:
        if not isinstance(batch, str) or not 1 <= len(batch) <= 3:
            raise ValueError("Choose one to three keys without spaces")
        for key in batch:
            if key not in menu or key in seen or len(seen) >= 6:
                raise ValueError("Choose at most six distinct menu keys in total")
            seen.add(key)


def requests(folder):
    return [(folder / f"ask-{i}.txt").read_text(encoding="ascii")
            for i in range(1, 4) if (folder / f"ask-{i}.txt").exists()]


def main():
    session, *action = sys.argv[1:]
    if not re.fullmatch("[0-9]{2}", session):
        raise SystemExit("Invalid session")
    folder = Path(__file__).parent / session
    packet = json.loads((folder / "input.json").read_text(encoding="utf-8"))
    if (folder / "answer.txt").exists():
        raise SystemExit("Response already recorded")
    if not action:
        print(packet["prompt"])
    elif len(action) == 2 and action[0] == "ask":
        batches = requests(folder) + [action[1]]
        try:
            validate(batches, packet["menu"])
        except ValueError as error:
            raise SystemExit(str(error))
        with (folder / f"ask-{len(batches)}.txt").open("x", encoding="ascii") as stream:
            stream.write(action[1])
        print("\n".join(packet["menu"][key] for key in action[1]))
    elif action == ["submit"]:
        with (folder / "answer.txt").open("x", encoding="utf-8") as stream:
            stream.write(sys.stdin.read().removesuffix("\n"))
        print("Recorded")
    else:
        raise SystemExit("Unknown action")


if __name__ == "__main__":
    main()
