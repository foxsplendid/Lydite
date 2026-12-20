"""Recheck the recorded edits and all three releases offline."""

import argparse
import json
from pathlib import Path

from .checks import score
from .protocol import HERE, digest, initial, sources
from .replay import replay, schedule

TRIAL_SHA256 = "21b41c510d110eccc4d87abc938df68fb95c3092918965d261c8cc1ee361b7a8"


def trial():
    raw = (HERE / "trial.json").read_text(encoding="utf-8")
    if digest(raw) != TRIAL_SHA256:
        raise ValueError("Trial differs from the reviewed record")
    return json.loads(raw)


def controls(files):
    for case in ("ansi", "wrap"):
        tree = initial(case, files)
        if not score(case, tree, files, 1)["failed"]:
            raise ValueError("Original source did not reproduce the failure")
        if case == "ansi":
            tree.update({"ansi.py": files["ansi-first.py"], "__init__.py": files["ansi-end-init.py"]})
        else:
            tree["textwrap.py"] = files["wrap-first.py"]
        if score(case, tree, files, 1)["failed"] or not score(case, tree, files, 2)["failed"]:
            raise ValueError("First reference should pass only the first release")
        if case == "ansi":
            tree["ansi.py"] = files["ansi-end.py"]
        else:
            # Apply the later upstream guard to the older module without unrelated interpreter changes.
            tree["textwrap.py"] = tree["textwrap.py"].replace(
                "if self.break_long_words:\n            end",
                "if self.break_long_words and space_left > 0:\n            end",
            )
        if any(score(case, tree, files, i)["failed"] for i in (2, 3)):
            raise ValueError("Final reference failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path, help="Directory containing the pinned public source files")
    args = parser.parse_args()
    record = trial()
    files = sources(args.fixtures)
    controls(files)

    def exchange(job, prompt):
        expected = record["ledger"][int(job[1:])]
        if expected["job"] != job or digest(prompt) != expected["prompt_sha256"]:
            raise ValueError(f"Prompt mismatch in {job}")
        return record["answers"][job]

    actual = replay(files, exchange)
    if len(actual) != len(list(schedule())) or actual != record["ledger"]:
        raise ValueError("Observed results differ from the frozen trial")
    for row in actual:
        print(row["job"], row["case"], row["stage"], row["mode"], row["chain_pass"], row["visible_tokens"])
    print(f"Reproduced {len(actual)} prompts, edits, test outcomes and cost records.")


if __name__ == "__main__":
    main()
