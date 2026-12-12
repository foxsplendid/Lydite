"""Reconstruct a frozen trial and score only reviewed patches on isolated source snapshots."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import subprocess

from eval.handoff.stats import paired
from lydite.folding import estimate_tokens

from .cases import CASES
from .grade import patch, reference
from .protocol import (
    CONDITIONS, KEYS, MEMORY_BUDGET, MODELS, memory, order, reader, recheck, replies, selection, writer,
)
from .record import ROTATION, protocol_digest, rotated_prompt
from .sessions import asset
from .source import canonical, controls, digest, run, snapshots

TRIAL = Path(__file__).with_name("trial.json")
REVIEWED = "8ae3018a79de489643007ffc3e5b0293a598428888d444bc0b640b126cd9e1fc"
RELAYED = {"18", "69", "75", "78"}


def reviewed() -> dict:
    """A human review boundary, not a sandbox for arbitrary model-generated code."""
    text = TRIAL.read_text(encoding="utf-8")
    if digest(text) != REVIEWED:
        raise ValueError("The recorded submissions do not match the reviewed trial")
    trial = json.loads(text)
    if protocol_digest() != trial["protocol_sha256"]:
        raise ValueError("Protocol drift")
    if trial["effort"] != "medium" or set(trial["cases"]) != {c.repo for c in CASES}:
        raise ValueError("Incomplete or unexpected trial")
    return trial


def grade(case, base: dict, answer: str, expected: dict) -> dict:
    try:
        updated = patch(base[case.path], case.target, answer)
    except (SyntaxError, ValueError):
        return {"status": "invalid", "passed": False}
    if updated is None:
        return {"status": "abstained", "passed": False}
    try:
        actual = run(case, {**base, case.path: updated}, "tests")
    except (RuntimeError, subprocess.TimeoutExpired):
        return {"status": "runtime_error", "passed": False}
    if actual.keys() != expected.keys() or any(actual[g].keys() != expected[g].keys() for g in expected):
        raise ValueError("Incomplete test output")
    failed = [f"{g}.{k}" for g in expected for k in expected[g] if actual[g][k] is not True]
    return {"status": "failed" if failed else "passed", "failed": failed, "passed": not failed}


def usage(prompt: str, notes: str, result: dict, probes: dict, writing: int) -> dict:
    query = result["ask"]
    if len(query) > 2 or len(set(query)) != len(query) or not set(query) <= probes.keys():
        raise ValueError("Malformed probe request")
    reply = "\n".join(probes[k] for k in query)
    io = {"input": estimate_tokens(prompt), "output": estimate_tokens(result["answer"]),
          "probe_io": estimate_tokens(query) + estimate_tokens(reply)}
    return {**io, "memory": estimate_tokens(notes), "requests": len(query), "rounds": int(bool(query)),
            "reader_only": sum(io.values()), "writer": writing, "total": writing + sum(io.values())}


def visibility(condition: str, frozen: dict, changed: set, query: str) -> dict:
    shown = set(KEYS if condition == "history" else "" if condition == "cold" else frozen["keys"])
    if condition in frozen["checks"]:
        shown = {k for k in shown if frozen["checks"][condition][k] == "retained"}
    return {"changed_rechecked": len(set(query) & changed), "same_repeated": len(set(query) - changed),
            "visible_repeated": len(shown.intersection(query) - changed),
            "stale_visible": len(shown & changed), "stale_unchecked": len((shown & changed) - set(query)),
            "accurate_visible": len(shown - changed)}


def position_check(case, record, old: dict, changed: set) -> dict:
    shift = record["rotation"]
    prompt = rotated_prompt(case, old)
    if (shift["ask"] or shift["model"] != record["writer"]["model"]
            or shift["prompt_sha256"] != digest(prompt)):
        raise ValueError("Invalid order control")
    prior = set(record["asset"]["keys"])
    letters = selection(shift["answer"])
    original = letters.translate(str.maketrans(KEYS, ROTATION))
    return {"letters": letters, "original": original, "overlap": len(set(original) & prior),
            "same_letters": set(letters) == prior, "same_facts": set(original) == prior,
            "obsolete": len(set(original) & changed),
            "writer_cost": estimate_tokens(prompt) + estimate_tokens(shift["answer"]),
            "reason_over": max(0, len(json.loads(shift["answer"])["reason"]) - 180)}


def coverage(case, trees, old, changed, record) -> dict:
    """Post hoc: would saving every old fact have covered the unchanged probes cold readers requested?"""
    eligible = set()
    for keys in (KEYS[:2], KEYS[2:]):
        checks = recheck(case, trees, old, keys, "symbol_ast")
        eligible.update(k for k in keys if checks[k] == "retained")
    selected = set(record["asset"]["keys"])
    cold = [k for response in record["reads"].values() if response["condition"] == "cold"
            for k in response["ask"] if k not in changed]
    return {"all_eligible": len(eligible), "stale_eligible": len(eligible & changed),
            "cold_stable": len(cold), "cold_selected": sum(k in selected for k in cold),
            "cold_selected_eligible": sum(k in selected & eligible for k in cold),
            "cold_eligible": sum(k in eligible for k in cold)}


def replay(root: Path) -> dict:
    trial = reviewed()
    jobs = order(len(CASES))
    rows, assets, positions, reach = [], {}, {}, Counter()
    for i, case in enumerate(CASES):
        record = trial["cases"][case.repo]
        trees = snapshots(root, case)
        data = controls(case, trees)
        base = trees[case.base]
        corrected = reference(base[case.path], trees[case.fix][case.path], case.target)
        if run(case, {**base, case.path: corrected}, "tests") != data["after"]:
            raise ValueError("The upstream body alone was insufficient")
        old, current = data["old"], data["current"]
        changed = {k for k in KEYS if canonical(old[k]) != canonical(current[k])}
        decision = dict(record["writer"])
        w_prompt = writer(case, old)
        if (decision.pop("model") != MODELS[i % 2] or decision["ask"] or decision["prompt_sha256"] != digest(w_prompt)
                or record["probe_sha256"] != digest(canonical(current))):
            raise ValueError("Writer or probe mismatch")
        frozen = asset(case, trees, old, decision)
        if frozen != record["asset"]:
            raise ValueError("Asset or verification result changed")
        positions[case.repo] = position_check(case, record, old, changed)
        reach.update(coverage(case, trees, old, changed, record))
        w_cost = estimate_tokens(w_prompt) + estimate_tokens(decision["answer"])
        assets[case.repo] = {
            **frozen, "changed": "".join(sorted(changed)), "writer_cost": w_cost,
            "reason_over": max(0, len(json.loads(decision["answer"])["reason"]) - 180),
            "repair_checks": len(data["before"]["fix"]), "controls": len(data["before"]["control"]),
        }
        expected = {f"{n:02}": (model, cond) for n, (idx, model, cond) in enumerate(jobs, len(CASES)) if i == idx}
        if expected.keys() != record["reads"].keys():
            raise ValueError("Unexpected reader assignments")
        for session, (model, cond) in expected.items():
            result = record["reads"][session]
            notes = memory(case, old, frozen["keys"], cond, frozen["checks"])
            prompt = reader(case, base[case.path], notes)
            if (result["model"], result["condition"], result["prompt_sha256"]) != (model, cond, digest(prompt)):
                raise ValueError("Reader model, condition or prompt mismatch")
            writing = 0 if cond in ("cold", "history") else w_cost
            rows.append({
                "repo": case.repo, "task": case.target, "reader": model, "condition": cond,
                "budget": MEMORY_BUDGET, "asset_sha256": frozen["asset_sha256"], "session": session,
                **grade(case, base, result["answer"], data["after"]),
                **usage(prompt, notes, result, replies(current), writing),
                **visibility(cond, frozen, changed, result["ask"]),
            })
    omitted = {(r["reader"], r["repo"]) for r in rows if r["session"] in RELAYED}
    direct = [r for r in rows if (r["reader"], r["repo"]) not in omitted]
    return {"assets": assets, "rows": rows, "totals": totals(rows), "positions": positions,
            "cost": costs(rows, assets, positions),
            "coverage": reach, "direct_only": totals(direct),
            "pairs": {cond: paired(rows, cond, "symbol") for cond in CONDITIONS if cond != "symbol"}}


def totals(rows: list) -> dict:
    result = {}
    for model in MODELS:
        for condition in CONDITIONS:
            group = [r for r in rows if r["reader"] == model and r["condition"] == condition]
            counts = Counter()
            for row in group:
                counts.update({k: int(v) for k, v in row.items() if isinstance(v, int) and k != "budget"})
            result.setdefault(model, {})[condition] = {"tasks": len(group), **counts}
    return result


def costs(rows: list, assets: dict, positions: dict) -> dict:
    """Charge each recorded response once, even when several conditions share one writer."""
    writers = sum(a["writer_cost"] for a in assets.values())
    readers = sum(r["reader_only"] for r in rows)
    rotation = sum(a["writer_cost"] for a in positions.values())
    by_condition = Counter()
    for row in rows:
        by_condition[row["condition"]] += row["reader_only"]
    shared = {k: n + (0 if k in ("cold", "history") else writers) for k, n in by_condition.items()}
    return {"reader_text": readers, "writer_text": writers, "rotation_text": rotation,
            "main_text": writers + readers, "all_text": writers + readers + rotation,
            "probe_rounds": sum(r["rounds"] for r in rows), "probe_requests": sum(r["requests"] for r in rows),
            "per_condition_shared_writer": shared}
