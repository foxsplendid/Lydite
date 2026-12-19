"""One public fix split into two live repairs, followed by a blind two-file maintenance check."""

import argparse
import ast
from dataclasses import replace
import json
from pathlib import Path
import sys

from eval.repairs.protocol import MODELS
from eval.repairs.source import _git, canonical, digest

from .cases import STORIES
from .maintenance import recover, review_packet
from .protocol import apply, parse
from .replay import totals, usage
from .sessions import protocol_digest
from .source import tree
from .upstream import check

BASE = "41dc19f123afb81105310de6de451235c306f711"
FIX = "fe856316136e74e2ffac47c7a3b721f3f0b0ecd9"
FIELDS, SCHEMA = ("src/marshmallow/" + name + ".py" for name in ("fields", "schema"))
TEST = "tests/test_fields.py"
STORY = replace(
    STORIES[3], prefix=BASE, probes=(),
    modules={
        "schema": ("BaseSchema.load", "BaseSchema._do_load", "BaseSchema._deserialize",
                   "BaseSchema._call_and_store", "BaseSchema._invoke_load_processors"),
        "fields": ("Field.deserialize", "Field._validate_missing", "Nested._deserialize", "Nested._load",
                   "List._deserialize", "Tuple._deserialize", "Mapping._deserialize"),
    },
)
FIRST = (
    "Loading a list or tuple containing Nested fields ignores partial. Fix both sequence types. "
    "Keep changes specific to mapping fields for a later issue."
)
SECOND = (
    "A prior repair targeted lists and tuples. Complete partial propagation for dicts with nested values. "
    "Preserve earlier behavior and support both key and value deserializers."
)
RELEASE = (
    "Review a working copy after earlier repairs to lists, tuples and dictionaries with nested values. "
    "Some, all or none of the repairs may still be present. Fix remaining issues only. "
    "If already correct, leave the working copy unchanged."
)
CONTRACT = (
    " Respect partial=True and dotted paths from the constructor or load call. "
    "Keep required-field errors for unrelated paths, validation details and normal loads."
)
CONTAINERS = ("list", "tuple", "dict")
REVIEWED = "ecabf68bf644ade9175d94aba32347ab55ff6bebc310dabe591117ec87a5edd4"


def inputs(root):
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError("Use Python 3.11 with stdlib distutils for this historical revision")
    repo = root / "marshmallow.git"
    if _git(repo, "rev-parse", FIX + "^").decode().strip() != BASE:
        raise ValueError("Changed nested parent")
    base = _git(repo, "cat-file", "blob", FIX + ":tests/base.py").decode()
    fields, = [n for n in ast.parse(base).body if isinstance(n, ast.Assign)
               and getattr(n.targets[0], "id", None) == "ALL_FIELDS"]
    suite = {
        TEST: _git(repo, "cat-file", "blob", FIX + ":" + TEST).decode(),
        "tests/__init__.py": "",
        "tests/base.py": "from marshmallow import fields\n" + ast.get_source_segment(base, fields) + "\n",
    }
    parent, fixed = ({k: v for k, v in tree(root, STORY, rev).items() if k.startswith(STORY.package + "/")}
                     for rev in (BASE, FIX))
    if {p for p in fixed if parent.get(p) != fixed[p]} != {FIELDS, SCHEMA}:
        raise ValueError("Expected two changed modules")
    return parent, fixed, suite


def results(files, suite, expected=None):
    report = check(STORY, files, suite, modules=("test_fields",))
    if len(report) != 55 or (expected is not None and expected.keys() != report.keys()):
        raise ValueError("Unexpected test inventory")
    return report


def key_propagation(files):
    """Post hoc check of the earlier mapping request, scored outside the 55 upstream cases."""
    fixture = """from marshmallow import Schema, fields

def test_partial_key():
    seen = []

    class Key(fields.String):
        def _deserialize(self, value, attr, data, **kwargs):
            seen.append(kwargs.get("partial"))
            return super()._deserialize(value, attr, data, **kwargs)

    class Family(Schema):
        children = fields.Dict(keys=Key(), values=fields.Integer())

    data = {"children": {"x": "2"}}
    assert Family().load(data, partial=True) == {"children": {"x": 2}}
    Family(partial=("children.age",)).load(data)
    assert seen == [True, ["age"]]
"""
    result = check(STORY, files, {"tests/test_key.py": fixture}, modules=("test_key",))
    return result["tests.test_key.test_partial_key"]


def measurements(report):
    return {str(i): report[f"tests.test_fields.Test{name.title()}Nested.test_{name}_nested_partial_propagated_to_nested"]
            for i, name in enumerate(CONTAINERS, 1)}


def receipt(before, after, suite, report, joint, *, current_issue=None):
    paths = [TEST, FIELDS] + ([SCHEMA] if joint else [])
    earlier = SECOND + CONTRACT if current_issue is not None else None
    return recover(before, after, suite, paths, measurements(report), earlier=earlier, current=current_issue)


def packet(files, report, issue, notes):
    checks = {str(i): f"{i}. Current upstream partial propagation check for {name} of Nested"
              for i, name in enumerate(CONTAINERS, 1)}
    return review_packet(STORY, files, issue + CONTRACT, notes, checks, measurements(report), "3.11")


def jobs():
    """Use a single session per distinct prompt, sharing identical field and joint decisions."""
    items = [(state, model, policy)
             for state in ("intact", "fields_reverted", "schema_reverted")
             for model in MODELS
             for policy in (("cold", "field", "joint") if state == "schema_reverted" else ("cold", "joint"))]
    ordered = sorted(items, key=lambda v: digest("nested-01:" + canonical(v)))
    # Separate follow-up after testing a requirement omitted from the public regression suite.
    extra = [(s, m, "issue") for s, m, p in ordered if p == "joint"]
    ordered.extend(sorted(extra, key=lambda v: digest("nested-02:" + canonical(v))))
    return {f"{n:02}": job for n, job in enumerate(ordered, 2)}


def releases(parent, final, suite, passing):
    for state, revert in (("intact", None), ("schema_reverted", SCHEMA), ("fields_reverted", FIELDS)):
        files = {**final, revert: parent[revert]} if revert else final
        current = results(files, suite, passing) if revert else passing
        notes = {"cold": "", "field": receipt(final, files, suite, passing, False),
                 "joint": receipt(final, files, suite, passing, True)}
        if (notes["joint"] == notes["field"]) != (revert != SCHEMA):
            raise ValueError("Unexpected overlap of file checks")
        notes["issue"] = receipt(final, files, suite, passing, True, current_issue=SECOND + CONTRACT)
        if notes["issue"] != notes["joint"] + "\nEarlier task text: " + SECOND + CONTRACT:
            raise ValueError("Unexpected change outside task context")
        for number, (scenario, model, policy) in jobs().items():
            if scenario == state:
                yield number, state, model, policy, files, current, notes[policy]


def reviewed():
    data = Path(__file__).with_name("nested.json").read_text(encoding="utf-8")
    if digest(data) != REVIEWED:
        raise ValueError("Unreviewed nested records")
    trial = json.loads(data)
    records = trial["sessions"]
    if (trial["protocol_sha256"] != protocol_digest() or trial["effort"] != "medium"
            or set(records) != {"00", "01", *jobs()}):
        raise ValueError("Unexpected nested trial")
    return records


def replay(root):
    records = reviewed()
    rows = []
    parent, fixed, suite = inputs(root)
    baseline = results(parent, suite)
    controls = {}
    for label, files in (("parent", parent), ("only_fields", {**parent, FIELDS: fixed[FIELDS]}),
                         ("only_schema", {**parent, SCHEMA: fixed[SCHEMA]}), ("fix", fixed)):
        report = baseline if label == "parent" else results(files, suite, baseline)
        controls[label] = sum(report.values())
        if controls[label] != (55 if label == "fix" else 52) or set(measurements(report).values()) != {label == "fix"}:
            raise ValueError("Unexpected two-module control")

    if key_propagation(parent) or not key_propagation(fixed):
        raise ValueError("Mapping key control changed")

    def assess(number, state, model, policy, files, before, notes, issue):
        doc = packet(files, before, issue, notes)
        row = records[number]
        if (row["packet_sha256"] != digest(canonical(doc))
                or (row["state"], row["model"], row["policy"]) != (state, model, policy)):
            raise ValueError("Unexpected nested session")
        _, edits = parse(2, row["ask"], row["answer"], doc["menu"])
        updated = apply(STORY, files, row["ask"], edits)
        after = results(updated, suite, before) if edits else before
        keys = "".join(row["ask"])
        target = 54 if number == "00" else 55
        behavior = sum(after.values()) == target and measurements(after)["3"] == (target == 55)
        success = behavior and bool(edits) == (state != "intact")
        key_ok = key_propagation(updated)
        rows.append({
            "id": number, "state": state, "model": model, "policy": policy, "requests": len(keys),
            "rerun_requests": sum(k.isdigit() for k in keys), "before": sum(before.values()),
            "after": sum(after.values()), "changed": sorted(k for k in files if files[k] != updated[k]),
            "failed": [k for k in after if not after[k]], "behavior_passed": behavior,
            "passed": success, "key_propagation": key_ok, "cumulative": success and key_ok,
            **usage(doc, row, notes),
        })
        return updated, after

    first, r1 = assess("00", "sequences", MODELS[0], "cold", parent, baseline, "", FIRST)
    cue = receipt(parent, first, suite, baseline, True)
    final, r2 = assess("01", "mapping", MODELS[1], "joint", first, r1, cue, SECOND)
    if not all(r["passed"] for r in rows) or not rows[-1]["key_propagation"]:
        raise ValueError("Unexpected writer results")
    for job in releases(parent, final, suite, r2):
        assess(*job, RELEASE)
    return {"controls": controls, "reviews": totals([r for r in rows[2:] if r["policy"] != "issue"]),
            "by_policy": {p: totals([r for r in rows[2:] if r["policy"] == p])
                          for p in ("cold", "field", "joint", "issue")},
            "cost": totals(rows)["text"], "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    print(json.dumps(replay(parser.parse_args().repos), indent=2, sort_keys=True))
