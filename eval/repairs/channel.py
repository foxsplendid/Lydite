"""One blinded session, one optional batch of probes, one verbatim response. Never execute answers."""

import json
from pathlib import Path
import re
import sys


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
        return
    if action[0] == "ask" and len(action) == 2 and packet["probes"]:
        selected = action[1]
        if not re.fullmatch("[ABCD]{1,2}", selected) or len(set(selected)) != len(selected):
            raise SystemExit("Request one or two distinct letters")
        with (folder / "request.txt").open("x", encoding="ascii") as stream:
            stream.write(selected)
        print("\n".join(packet["probes"][key] for key in selected))
        return
    if action == ["submit"]:
        with (folder / "answer.txt").open("x", encoding="utf-8") as stream:
            stream.write(sys.stdin.read().removesuffix("\n"))
        print("Recorded")
        return
    raise SystemExit("Unknown action")


if __name__ == "__main__":
    main()
