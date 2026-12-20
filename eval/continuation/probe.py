"""Live, one-batch reader tool for an isolated collection directory."""

import json
from pathlib import Path
import sys


def query(keys, context):
    if not keys or len(keys) > 2 or len(set(keys)) != len(keys):
        raise ValueError("Use one or two distinct observation names")
    from eval.continuation.history import display, recover, slot
    rows = []
    for name in keys:
        if name in ("desk", "file"):
            value = context["desk_data"][name]
        elif context["demand"] and name in ("contract", "repro"):
            topic = slot(context["key"], context["stage"]) if name == "contract" else name
            value = display(recover(context["home"], context["key"], topic))
        else:
            raise ValueError("Unknown observation")
        rows.append(name + ": " + value + "\n")
    return "".join(rows)


if __name__ == "__main__":
    config = json.loads(Path("context.json").read_text(encoding="utf-8"))
    sys.path.insert(0, config["checkout"])
    names = sys.argv[1:]
    with Path("used.json").open("x", encoding="utf-8") as used:
        output = query(names, config)
        json.dump({"keys": names, "output": output}, used)
    sys.stdout.write(output)
