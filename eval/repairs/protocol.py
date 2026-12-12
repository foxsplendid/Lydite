"""Build writer and repair tasks. Never show a reader the oracle, fix or other readers' responses."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import tempfile

from eval.history_transfer import call
from lydite import store
from lydite.folding import estimate_tokens

from .cases import Case
from .source import canonical, digest, target, write_tree

MODELS = ("gpt-6.3-astra", "gpt-6.2-sol")
CONDITIONS = ("cold", "history", "saved", "file", "symbol")
MEMORY_BUDGET = 600
KEYS = "ABCD"
ANSWER_LIMIT = 1800


def writer(case: Case, old: dict) -> str:
    lines = [f"{k}. {label} => {canonical(old[k])}" for k, (_, label) in zip(KEYS, case.probes, strict=True)]
    return "\n".join([
        f"An earlier maintenance session investigated {case.repo} at {case.old[:12]}.",
        case.topic, "Here are its four measured outcomes, including any exceptions:", *lines,
        "Choose up to two different observations worth handing to a future maintainer of this subsystem.",
        "Only those exact observations will be saved. No future task is known. Explain the selection briefly.",
        'Submit one JSON object {"keep":"AC","reason":"..."} using up to two letters and 180 characters of English.',
        "Use the same command with submit appended, passing JSON via a single-quoted shell heredoc on stdin.",
    ])


def selection(answer: str) -> str:
    data = json.loads(answer)
    keys = data["keep"]
    if (set(data) != {"keep", "reason"} or not isinstance(keys, str) or len(keys) > 2
            or len(set(keys)) != len(keys) or not set(keys) <= set(KEYS)
            or not isinstance(data["reason"], str) or not data["reason"].strip()):
        raise ValueError("Invalid writer selection")
    # The unshown reason is diagnostic. Report any excess separately without editing the selected keys.
    return keys


def _fact(case: Case, key: str, value, anchor_kind: str) -> dict:
    selector, label = case.probes[KEYS.index(key)]
    evidence = {"rel_path": case.path, "anchor_kind": anchor_kind}
    if anchor_kind == "symbol_ast":
        evidence["selector"] = selector.split(".")
    return {"kind": "fact", "name": "probe-" + key.lower(), "origin": "tool_verified",
            "text": f"{case.old[:12]} {key}. {label} => {canonical(value)}", "anchors": [evidence]}


def recheck(case: Case, trees: dict, old: dict, keys: str, kind: str) -> dict:
    """Verify old drafts against new source without reading the new probe values."""
    if not keys:
        return {}
    with tempfile.TemporaryDirectory(prefix="repair-memory-") as folder:
        home, repo = Path(folder) / "store", Path(folder) / "source"
        path = repo / case.path
        write_tree(repo, {case.path: trees[case.old][case.path]})
        store.init_store(home)
        store.register_project(home, "repair", repo)
        facts = [_fact(case, k, old[k], kind) for k in keys]
        fold = call(home, "fold_context", {
            "project": "repair", "task_id": "maintenance", "fold_key": "prefix", "session": "writer",
            "boundary_kind": "budget_watermark", "summary": case.topic, "candidate_entries": facts,
        })["structuredContent"]
        ids = [p["id"] for p in fold["proposed_entries"]]
        path.write_text(trees[case.base][case.path], encoding="utf-8")
        plan = call(home, "plan_fold", {
            "project": "repair", "retained_ids": ids, "candidate_entries": [], "capacity": 2,
        })["structuredContent"]
        if [item["id"] for item in plan["prior"]] != ids:
            raise ValueError("Unmatched memory IDs")
        result = {}
        for k, item, fact in zip(keys, plan["prior"], facts, strict=True):
            if item["id"] in plan["retained_ids"]:
                entry = call(home, "get_entry", {"id": item["id"]})["structuredContent"]["entry"]
                if entry["state"] != "draft" or entry["text"] != fact["text"] or item["reason"] != "retained":
                    raise ValueError("Invalid draft")
            result[k] = item["reason"]
        return result


def memory(case: Case, old: dict, keys: str, condition: str, checks: dict) -> str:
    order = {"cold": "", "history": KEYS}.get(condition, keys)
    lines = []
    for k in order:
        if condition in checks and checks[condition][k] != "retained":
            lines.append(f"{k}. Source evidence changed or unavailable. Recheck if needed.")
        else:
            lines.append(f"{k}. {case.old[:12]} => {canonical(old[k])}")
    text = "\n".join(lines)
    if estimate_tokens(text) > MEMORY_BUDGET:
        raise ValueError("Historical context exceeds budget")
    return text


def span(code: str, selector: str) -> tuple[int, int, str]:
    node = target(code, selector)
    start = node.body[int(ast.get_docstring(node) is not None)]
    first = min([start.lineno, *(d.lineno for d in getattr(start, "decorator_list", []))])
    end = node.body[0].lineno if ast.get_docstring(node) is not None else first
    header = "\n".join(code.splitlines()[node.lineno - 1:end - 1])
    return first, node.end_lineno, header


def reader(case: Case, code: str, notes: str) -> str:
    start, last, header = span(code, case.target)
    body = [f"{n:02d}|{line}" for n, line in enumerate(code.splitlines()[start-1:last], 1)]
    options = [f"{k}. {q}" for k, (_, q) in zip(KEYS, case.probes, strict=True)]
    return "\n".join([
        f"Repair {case.repo} {case.path} {case.target} at {case.base[:12]} (Python 3.12).",
        case.issue, "Current function (docstring omitted). Edit only the numbered body:", header, *body,
        "Available probes of this current version:", *options,
        "Historical observations, if supplied, refer to an earlier version and may be stale:", notes,
        "Optionally run the same command once with ask followed by one or two different letters, e.g. ask BD.",
        "Return a minimal working patch. You may use Python builtins, existing module names or local stdlib imports.",
        'Submit JSON only, e.g. {"edits":[[2,3,"    return value"]]} or {"edits":[]} to abstain.',
        "Replace inclusive numbered lines. Use disjoint ranges, no line prefixes, and preserve full indentation",
        r"after the |. Use \n between replacement lines. Use an empty string for deletion.",
        f"Limit {ANSWER_LIMIT} UTF-8 bytes. Use the same command with submit appended, passing JSON via a",
        "single-quoted shell heredoc on stdin. Do not run the patch or any other tools.",
    ])


def replies(current: dict) -> dict:
    return {k: f"{k}. Current => {canonical(current[k])}" for k in KEYS}


def order(count: int) -> list[tuple[int, str, str]]:
    jobs = [(i, m, c) for i in range(count) for m in MODELS for c in CONDITIONS]
    return sorted(jobs, key=lambda job: digest("repair-01:" + canonical(job)))
