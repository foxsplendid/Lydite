#!/usr/bin/env python3
"""Replay real Python signature changes without importing or executing historical code."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lydite import folding, mcp_server, store  # noqa: E402

# Each attempt names a keyword missing at the first revision. The second revision is
# read only after the writer has handed off. Candidate order carries no scoring role.
A = "0b708e55a9070c84550d62c4a24923840694e600"
B = "b4461247408135201cc4c25f1ac10fd0ef6bb352"
C = "73308f161c9d9d3b1ac6a3cfb1a10dde1d4c069d"
D = "82831f732da85c2d4a1ed99e9af2f1c9956aa347"
CASES = {
    "validation": (A, B, "invalidation", "cache", ("verify_anchor", "_chunks", "scan_and_mark_stale")),
    "lookup": (A, B, "store", "recon_out", ("export_store", "search_entries", "register_project")),
    "capture": (B, C, "store", "from_fold", ("store_status", "export_store", "_propose_validated_tx")),
    "evidence": (C, D, "transcripts", "quarantined_sessions",
                 ("_session_trust_map_ro", "_normalize_capture_ts", "fetch_entry_evidence_ro")),
    "visibility": (C, D, "store", "include_quarantined_excerpts", ("db_path", "get_entry", "search_entries")),
}
BUDGET = 600


def source(revision: str, module: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{revision}:lydite/{module}.py"], cwd=ROOT)


def declarations(code: bytes, keyword: str, names: tuple[str, ...]) -> set[str]:
    """Independent oracle for explicit named parameters, not runtime call success."""
    found = set()
    accepted = set()
    for node in ast.parse(code).body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            if node.name in found or node.args.kwarg or node.decorator_list:
                raise ValueError(f"Ambiguous declaration for {node.name}")
            found.add(node.name)
            if keyword in {arg.arg for arg in node.args.args + node.args.kwonlyargs}:
                accepted.add(node.name)
    if found != set(names):
        raise ValueError("Missing function in historical source")
    return accepted


def call(home: Path, name: str, arguments: dict) -> dict:
    # Each side has a fresh server. Only persisted memory can bridge this boundary.
    server = mcp_server.MCPServer(root=home, default_agent="history-reader")
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}})
    result = reply["result"]
    if result.get("isError"):
        raise ValueError(result["content"][0]["text"])
    return result


def observation(case: str) -> dict:
    before, _, module, keyword, names = CASES[case]
    if declarations(source(before, module), keyword, names):
        raise ValueError(f"{case}: invalid initial failure")
    return {"module": module, "keyword": keyword, "missing_from": list(names)}


def handoff(case: str, condition: str, selected: list[str]) -> tuple[dict, dict]:
    """Return the reader's input and a separate private diagnostic for the scorer."""
    before, after, module, keyword, names = CASES[case]
    prior = observation(case)
    if (not isinstance(selected, list) or any(name not in names for name in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError(f"{case}: invalid writer selection")
    text = ""
    metadata = {}
    if condition == "history":
        text = "Prior observations: " + json.dumps(prior, sort_keys=True)
    elif condition == "summary" and selected:
        text = f"Previously, {keyword} was missing from " + ", ".join(selected) + "."
    elif condition in ("symbol_ast", "file_blob") and selected:
        with tempfile.TemporaryDirectory(prefix="lyd-history-") as tmp:
            base = Path(tmp)
            repo, home = base / "src", base / "home"
            repo.mkdir()
            path = repo / f"{module}.py"
            path.write_bytes(source(before, module))
            store.init_store(home)
            store.register_project(home, "history", repo)
            blocked = []
            for name in selected:
                anchor = {"rel_path": path.name, "anchor_kind": condition}
                if condition == "symbol_ast":
                    anchor["selector"] = [name]
                blocked.append({"hypothesis": f"Pass {keyword} to {name}",
                                "failure_evidence": "Keyword absent from previous declaration.",
                                "anchors": [anchor]})
            args = {"project": "history", "task_id": case, "max_tokens": BUDGET}
            call(home, "fold_context", {
                **args, "fold_key": case, "session": "writer", "boundary_kind": "dead_end_abandoned",
                "summary": "Checked keyword support before the update.", "dead_ends": blocked,
            })
            path.write_bytes(source(after, module))
            frame = call(home, "get_continuation_frame", args)
            text = frame["content"][0]["text"]
            metadata = frame["structuredContent"]
            if metadata["text"] != text:
                raise ValueError(f"{case}: MCP text differs from the budgeted frame")
    if folding.estimate_tokens(text) > BUDGET:
        raise ValueError("Handoff exceeded memory budget")
    return {"module": module, "keyword": keyword, "candidates": list(names), "memory": text}, metadata


def score(answers: dict) -> dict:
    """Score exactly one independent probe per case. No missing observation is a success."""
    if not isinstance(answers, dict) or set(answers) != set(CASES):
        raise ValueError("Supply exactly one answer per case")
    passed = {}
    for case, (_, after, module, keyword, names) in CASES.items():
        if answers[case] is None:
            passed[case] = None
            continue
        if answers[case] not in names:
            raise ValueError(f"{case}: unknown function")
        passed[case] = answers[case] in declarations(source(after, module), keyword, names)
    return {"correct": sum(v is True for v in passed.values()), "abstained": sum(v is None for v in passed.values()),
            "total": len(passed), "cases": passed}


def diagnose() -> dict:
    """Count stale blocks and unnecessary retries independently of reader decisions."""
    report = {}
    for condition in ("file_blob", "symbol_ast"):
        retained = stale = retried = unnecessary = 0
        for case, (_, after, module, keyword, names) in CASES.items():
            _, frame = handoff(case, condition, list(names))
            current = declarations(source(after, module), keyword, names)
            if len(current) != 1:
                raise ValueError(f"{case}: expected exactly one newly supported keyword")
            avoid = {item["hypothesis"] for item in frame["active_dead_ends"]}
            retry = {item["hypothesis"] for item in frame["retest_needed_dead_ends"]}
            for name in names:
                hypothesis = f"Pass {keyword} to {name}"
                if (hypothesis in avoid) == (hypothesis in retry):
                    raise ValueError(f"{case}: missing or ambiguous disposition for {name}")
                if name in current:
                    retried += int(hypothesis in retry)
                    stale += int(hypothesis in avoid)
                else:
                    retained += int(hypothesis in avoid)
                    unnecessary += int(hypothesis in retry)
        report[condition] = {"failure_still_applies": retained, "unnecessary_retest": unnecessary,
                             "reopened_correctly": retried, "stale_block": stale}
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("diagnose", "observe", "resume", "score"))
    parser.add_argument("--condition", choices=("cold", "history", "summary", "file_blob", "symbol_ast"),
                        default="symbol_ast")
    args = parser.parse_args()
    if args.stage == "observe":
        result = {"instruction": "Select failed attempts worth saving at handoff. Return a JSON object "
                  "mapping each case to a list of function names, or [] to skip folding for that case.",
                  "observations": {case: observation(case) for case in CASES}}
    elif args.stage == "resume":
        plan = json.load(sys.stdin)
        if not isinstance(plan, dict) or set(plan) != set(CASES):
            parser.error("Supply one writer decision per case")
        result = {"instruction": "After a repository update you can inspect one function per case. "
                  "Choose the candidate most likely to explicitly declare the requested keyword now. "
                  "Return a JSON object mapping case names to function names.",
                  "tasks": {case: handoff(case, args.condition, plan[case])[0] for case in CASES}}
    elif args.stage == "score":
        result = score(json.load(sys.stdin))
    else:
        result = diagnose()
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
