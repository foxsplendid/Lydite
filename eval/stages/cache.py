"""Prospective replication on two TinyDB fixes. All four states use the same 111 checks."""

import argparse
from dataclasses import replace
import json
from pathlib import Path

from eval.repairs.grade import reference
from eval.repairs.protocol import MODELS
from eval.repairs.source import _git, canonical, digest
from lydite.folding import estimate_tokens

from .cases import STORIES
from .maintenance import recover, review_packet
from .protocol import apply, parse
from .replay import totals, usage
from .sessions import protocol_digest
from .source import tree
from .upstream import check

BEFORE = "e6112c7f35e055242f825a9eb44a25466492881d"
MAPPED = "f200118e1401cf49df009915d29475cca8920dbc"
BASE = "7e5dc031b5326971241f8322c0a1d8e3b50acd1a"
FIX = "1fa99fb3ff4e0f8ebd69d43a5fac7aa848b668d8"
QUERIES, TABLE = "tinydb/queries.py", "tinydb/table.py"
STORY = replace(
    STORIES[1], prefix=FIX, probes=(),
    modules={
        "queries": ("Query.map", "Query._generate_test", "QueryInstance.__init__", "QueryInstance.__call__",
                    "QueryInstance.__eq__", "QueryInstance.__hash__", "QueryInstance.is_cacheable",
                    "QueryInstance.__and__", "QueryInstance.__or__", "QueryInstance.__invert__"),
        "table": ("Table.__iter__", "Table.search", "Table.count", "Table.clear_cache"),
        "utils": ("LRUCache.get", "LRUCache.__setitem__"),
    },
)
ISSUE = (
    "Review query composition and table search after recent changes. Some callers report exceptions "
    "when searching with plain Python predicates. Check that ordinary filters, callable expressions "
    "and cache opt-outs still work across repeated searches. Restore broken behavior only. "
    "Leave a working copy unchanged if already correct."
)
TASKS = {
    "checks": None,
    "other": "Keep result handling predictable. Each search must return a distinct list so the caller may remove a row without changing later results. Keep document identifiers and order intact. An empty search result is still a valid result.",
    "relevant": "Keep opt-outs through query composition. A mapped expression can depend on mutable state. AND and OR must preserve an opt-out from either operand, as must inversion. A regular callable without an opt-out is cacheable by default.",
}
STATES = {"intact": (), "search": (TABLE,), "composition": (QUERIES,), "both": (QUERIES, TABLE)}
PROBES = (
    ("Map a function over a field", "tests.test_queries.test_callable_in_path_with_map"),
    ("Check a mutable callable in a query path", "tests.test_tables.test_query_cache_with_mutable_callable"),
    ("Search using a lambda with explicit cache opt-out", "tests.test_tinydb.test_lambda_query"),
)
MODULES = ("test_queries", "test_tables", "test_tinydb", "test_history")
REVIEWED = "1b67c960257cb541ba4ae1e763989507d3c9cb0b50f55a537c98c05d1b9c5f1c"

# Independent additions. Only the three named upstream outcomes are available in the menu.
HISTORY = """import operator

import pytest
from tinydb import where


def test_plain_predicate(db):
    def predicate(doc):
        return doc["char"] == "a"
    assert [row["char"] for row in db.search(predicate)] == ["a"]
    assert predicate in db._query_cache
    assert len(db.search(predicate)) == 1


def test_explicit_opt_out(db):
    def predicate(doc):
        return True
    predicate.is_cacheable = lambda: False
    assert len(db.search(predicate)) == 3
    assert not db._query_cache


@pytest.mark.parametrize("op", [operator.and_, operator.or_])
@pytest.mark.parametrize("swap", [False, True])
def test_mutable(db, op, swap):
    key = "a"
    moving = where("char").map(lambda value: "match" if value == key else "other") == "match"
    fixed = where("char").exists() if op is operator.and_ else where("char") == "missing"
    combined = op(fixed, moving) if swap else op(moving, fixed)
    assert [row["char"] for row in db.search(combined)] == ["a"]
    key = "b"
    assert [row["char"] for row in db.search(combined)] == ["b"]
    assert not combined.is_cacheable()
    assert not db._query_cache


def test_inverted(db):
    predicate = ~(where("char").map(str.upper) == "A")
    assert [row["char"] for row in db.search(predicate)] == ["b", "c"]
    assert not predicate.is_cacheable()


@pytest.mark.parametrize("op", [operator.and_, operator.or_])
def test_stable(db, op):
    a, b = where("char").exists(), where("char") == "a"
    plain = op(a, b)
    assert plain.is_cacheable() and plain == op(b, a)
    assert hash(plain) == hash(op(b, a))
    assert db.search(plain)
    assert plain in db._query_cache
"""


def jobs():
    items = [(s, m, p) for s in STATES for m in MODELS for p in ("cold", *TASKS)]
    items.sort(key=lambda job: digest("cache-01:" + canonical(job)))
    return {f"{n:02}": job for n, job in enumerate(items)}


def plan_hash():
    # The reviewed archive digest can only be filled in after the answers arrive.
    code = Path(__file__).read_text(encoding="utf-8").replace(REVIEWED, "pending", 1)
    common = Path(__file__).with_name("maintenance.py").read_text(encoding="utf-8")
    return digest(protocol_digest() + common + code)


def inputs(root):
    repo = root / "tinydb.git"
    for base, fix in ((BEFORE, MAPPED), (BASE, FIX)):
        if _git(repo, "rev-parse", fix + "^").decode().strip() != base:
            raise ValueError("Unexpected cache history")
    _git(repo, "merge-base", "--is-ancestor", MAPPED, BASE)
    files = tree(root, STORY, FIX)
    tests = ["tests/__init__.py", "tests/conftest.py", *(f"tests/{m}.py" for m in MODULES[:-1])]
    suite = {p: _git(repo, "cat-file", "blob", FIX + ":" + p).decode() for p in tests}
    suite["tests/test_history.py"] = HISTORY
    old = _git(repo, "cat-file", "blob", BEFORE + ":" + QUERIES).decode()
    query = files[QUERIES]
    for method in ("QueryInstance.__and__", "QueryInstance.__or__"):
        query = reference(query, old, method)
    rollback = {QUERIES: query, TABLE: _git(repo, "cat-file", "blob", BASE + ":" + TABLE).decode()}
    return files, rollback, suite


def packets(root):
    fixed, rollback, suite = inputs(root)
    controls = check(STORY, fixed, suite, modules=MODULES)
    if len(controls) != 111 or not all(controls.values()):
        raise ValueError("Bad cache controls")
    labels = {str(i): f"{i}. {name}" for i, (name, _) in enumerate(PROBES, 1)}
    outcomes = {str(i): controls[key] for i, (_, key) in enumerate(PROBES, 1)}
    anchors = [QUERIES, TABLE, *(f"tests/{m}.py" for m in MODULES[:-1])]
    for state, paths in STATES.items():
        current = {**fixed, **{p: rollback[p] for p in paths}}
        before = check(STORY, current, suite, modules=MODULES) if paths else controls
        failed = {k for k, passed in before.items() if not passed}
        expected = {k for k in controls if (QUERIES in paths and ".test_history.test_mutable[" in k)
                    or (TABLE in paths and k.endswith(".test_history.test_plain_predicate"))}
        if (before.keys() != controls.keys() or failed != expected
                or len(failed) != 4 * (QUERIES in paths) + (TABLE in paths)):
            raise ValueError("Changed rollback controls")
        notes = {"cold": ""}
        for policy, task in TASKS.items():
            text = recover(fixed, current, suite, anchors, outcomes, earlier=task, current=task)
            if task and text != notes["checks"] + "\nEarlier task text: " + task:
                raise ValueError("Inconsistent context")
            notes[policy] = text
        if estimate_tokens(notes["relevant"]) != estimate_tokens(notes["other"]):
            raise ValueError("Unmatched task lengths")
        observed = {str(i): before[key] for i, (_, key) in enumerate(PROBES, 1)}
        for number, (target, model, policy) in jobs().items():
            if target == state:
                note = notes[policy]
                packet = review_packet(STORY, current, ISSUE, note, labels, observed, "3.12")
                yield number, state, model, policy, packet, note, current, before, suite


def reviewed():
    raw = Path(__file__).with_name("cache.json").read_text(encoding="utf-8")
    if digest(raw) != REVIEWED:
        raise ValueError("Unreviewed cache trial")
    trial = json.loads(raw)
    if (trial["plan_sha256"] != plan_hash() or trial["effort"] != "medium"
            or trial["sessions"].keys() != jobs().keys()):
        raise ValueError("Unexpected cache protocol")
    return trial["sessions"]


def replay(root):
    records, rows = reviewed(), []
    for number, state, model, policy, packet, note, files, before, suite in packets(root):
        row = records[number]
        if ((row["state"], row["model"], row["policy"]) != (state, model, policy)
                or row["packet_sha256"] != digest(canonical(packet))):
            raise ValueError("Unexpected cache session")
        _, edits = parse(2, row["ask"], row["answer"], packet["menu"])
        updated = apply(STORY, files, row["ask"], edits)
        after = check(STORY, updated, suite, modules=MODULES) if edits else before
        if before.keys() != after.keys():
            raise ValueError("Unexpected cache test inventory")
        failed = [k for k in after if not after[k]]
        changed = sorted(k for k in files if files[k] != updated[k])
        keys = "".join(row["ask"])
        rows.append({
            "id": number, "state": state, "model": model, "policy": policy, "requests": len(keys),
            "test_requests": sum(k.isdigit() for k in keys),
            "read_multiple_files": int(len({STORY.index[k][0] for k in keys if k.isalpha()}) > 1),
            "edited_multiple_files": int(len(changed) > 1), "changed": changed, "failed": failed,
            "behavior_passed": not failed, "upstream_passed": all(".test_history." in k for k in failed),
            "passed": not failed and bool(edits) == (state != "intact"), **usage(packet, row, note),
        })
    return {"by_policy": {p: totals([r for r in rows if r["policy"] == p]) for p in ("cold", *TASKS)},
            "totals": totals(rows), "rows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    print(json.dumps(replay(parser.parse_args().repos), indent=2, sort_keys=True))
