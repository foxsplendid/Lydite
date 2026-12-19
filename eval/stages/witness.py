"""One exploratory release check. Preserve or withhold a measured counterexample after a real edit."""

import argparse
import ast
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from eval.history_transfer import call
from eval.repairs.protocol import MODELS
from eval.repairs.source import canonical, digest, target, write_tree
from lydite import store

from .continuation import fingerprint, tasks
from .longitudinal import checked
from .protocol import apply, menu, parse, prompt
from .sessions import respond
from .source import run
from .upstream import fixture

PATH = "tests/test_specifiers.py"
TEST = "TestSpecifierSet.test_specifier_filter"
ISSUE = (
    "Review a local working copy after two repairs. The identifier is a content digest. Check the "
    "version selection behavior for regressions. Keep automatic handling of development and prerelease "
    "versions across intersections, explicit overrides, output order, and exact === spellings. "
    "Preserve existing working behavior. Submit a minimal fix if needed or an empty edits list if correct."
)


def jobs():
    arms = {"open": ("cold", "measured", "verified"), "fixed": ("cold", "stale", "verified")}
    items = [(state, model, policy) for state, policies in arms.items() for model in MODELS for policy in policies]
    return {f"{i:02}": v for i, v in enumerate(sorted(items, key=lambda v: digest("probe-01:" + canonical(v))))}


def sample(files, test):
    """Use one concrete, pre-existing parameter row. Expose no other expected values."""
    fn = target(test, TEST)
    spec, setting, override, values, expected = ast.literal_eval(fn.decorator_list[0].args[1].elts[1])
    if spec != ">=1.0.dev1" or setting is not None or override is not None:
        raise ValueError("Unexpected regression case")
    program = (
        "import sys, json\nsys.path.insert(0, 'src')\n"
        "from packaging.specifiers import SpecifierSet\n"
        "print(json.dumps(list(SpecifierSet(sys.argv[1]).filter(json.loads(sys.argv[2])))))"
    )
    with tempfile.TemporaryDirectory(prefix="stage-example-") as tmp:
        write_tree(Path(tmp), files)
        actual = json.loads(subprocess.check_output(
            [sys.executable, "-IBS", "-c", program, spec, canonical(values)], cwd=tmp, timeout=8,
            env={"TMPDIR": tmp, "HOME": tmp, "TZ": "UTC"}, stdin=subprocess.DEVNULL,
        ))
    label = f"Filter {spec} over {canonical(values)} in automatic mode"
    return label, actual, expected


def verify(before, after, test, text):
    """Check the persisted draft before supplying its historical expected and observed values."""
    with tempfile.TemporaryDirectory(prefix="stage-witness-") as tmp:
        home, repo = Path(tmp) / "db", Path(tmp) / "repo"
        write_tree(repo, {**before, PATH: test})
        store.init_store(home)
        store.register_project(home, "release", repo)
        anchors = [{"anchor_kind": "symbol_ast", "rel_path": "src/packaging/specifiers.py",
                    "selector": ["SpecifierSet", "filter"]},
                   {"anchor_kind": "file_blob", "rel_path": PATH}]
        folded = call(home, "fold_context", {
            "project": "release", "task_id": "review", "fold_key": "counterexample", "session": "test",
            "boundary_kind": "budget_watermark", "summary": "Review version selection.",
            "candidate_entries": [{"kind": "fact", "name": "observed-failure", "origin": "tool_verified",
                                   "text": text, "anchors": anchors}],
        })["structuredContent"]
        draft, = folded["proposed_entries"]
        write_tree(repo, after)
        plan = call(home, "plan_fold", {"project": "release", "candidate_entries": [],
                                      "retained_ids": [draft["id"]], "capacity": 1})["structuredContent"]
        row, = plan["prior"]
        if row["reason"] == "anchor_changed" and not plan["retained_ids"]:
            return "Prior filter evidence changed. Recheck if relevant."
        if row["reason"] != "retained" or plan["retained_ids"] != [draft["id"]]:
            raise ValueError("Inconclusive evidence")
        entry = call(home, "get_entry", {"id": draft["id"]})["structuredContent"]["entry"]
        if entry["state"] != "draft" or entry["text"] != text:
            raise ValueError("Changed draft")
        return entry["text"]


def packets(root):
    parent = next(t for t in tasks(root, records=checked()) if t.row["id"] == "14")
    row, story = parent.row, parent.story
    if story.name != "packaging" or row["parents"] != ["00", "19"]:
        raise ValueError("Unexpected parent trajectory")
    before = apply(story, parent.files, row["ask"], row["edits"])
    fixed = apply(story, before, ["N"], [["N", 2, 2, "            prereleases = self.prereleases"]])
    suite = fixture(root, story, 1, continuation=True)
    label, actual, expected = sample(before, suite[PATH])
    if actual == expected or sample(fixed, suite[PATH])[1] != expected:
        raise ValueError("Example does not separate the two working copies")
    measurement = f"{digest(canonical(before))[:12]} {label} => {canonical(actual)}"
    failure = measurement + f". Upstream regression test expected {canonical(expected)}."
    for state, tree in (("open", before), ("fixed", fixed)):
        revision = digest(canonical(tree))
        view = replace(story, bases=(story.bases[0], revision), issues=(story.issues[0], ISSUE))
        validated = verify(before, tree, suite[PATH], failure)
        if (validated == failure) != (state == "open"):
            raise ValueError("Unexpected validity decision")
        notes = {"cold": "", "verified": validated, "stale": failure, "measured": measurement}
        choices = menu(view, tree, run(view, tree, "probes"))
        for number, (kind, model, policy) in jobs().items():
            if kind != state:
                continue
            text = prompt(view, 2, notes[policy]).replace("Use [] to abstain.", "Use [] if already correct.")
            packet = {"prompt": text, "menu": choices}
            claim = {"state": state, "model": model, "policy": policy, "packet_sha256": digest(canonical(packet))}
            yield number, claim, packet, view, tree, suite, parent.expected, notes[policy]


def protocol():
    return digest(fingerprint() + Path(__file__).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "collect", "replay"))
    parser.add_argument("repos", type=Path)
    parser.add_argument("--sessions", type=Path)
    args = parser.parse_args()
    if args.stage == "replay":
        from .witness_score import replay

        print(json.dumps(replay(args.repos), indent=2, sort_keys=True))
        return
    directory = args.sessions
    if not directory:
        parser.error("--sessions required")
    channel = Path(__file__).with_name("channel.py")
    if args.stage == "prepare":
        directory.mkdir(mode=0o700)
        shutil.copyfile(channel, directory / "channel.py")
        (directory / "protocol.sha256").write_text(protocol(), encoding="ascii")
        for number, _, packet, *_ in packets(args.repos):
            (directory / number).mkdir()
            (directory / number / "input.json").write_text(canonical(packet), encoding="utf-8")
        for number, (_, model, _) in jobs().items():
            print(number, model)
        return
    if ((directory / "protocol.sha256").read_text(encoding="ascii") != protocol()
            or (directory / "channel.py").read_bytes() != channel.read_bytes()):
        raise ValueError("Witness protocol changed")
    records = {}
    for number, claim, packet, *_ in packets(args.repos):
        raw = respond(directory / number, packet)
        parse(2, raw["ask"], raw["answer"], packet["menu"])
        records[number] = {**claim, **raw}
    print(json.dumps({"protocol_sha256": protocol(), "sessions": records, "effort": "medium"},
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
