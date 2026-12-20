"""One optional observation batch in a disposable collection directory."""

import json
from pathlib import Path
import sys

if __name__ == "__main__":
    keys = sys.argv[1:]
    available = json.loads(Path("options.json").read_text(encoding="utf-8"))
    if not keys or len(set(keys)) != len(keys) or not set(keys) <= set(available):
        raise SystemExit("Expected desk and/or sample, each at most once")
    with Path("used.json").open("x", encoding="utf-8") as f:
        json.dump(keys, f)
    for key in keys:
        print(key + ": " + available[key])
