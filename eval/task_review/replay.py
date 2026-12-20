"""Replay reviewed submissions with live per-stage checks. Never repair failed answers."""

from collections import defaultdict
import subprocess

from lydite.folding import estimate_tokens

from .fixtures import digest, run
from .policy import EXPECTED, POLICIES
from .protocol import MODES, apply, canonical, notes, packet, probes, schedule


def start(files, key):
    return {"source": files[f"{key}-1-base.py"], "modules": {}, "summary": ""}


def validate(key, stage, tree, answer):
    try:
        return apply(key, stage, tree, answer), False
    except (KeyError, TypeError, ValueError, SyntaxError, AttributeError):
        return tree, True


def grade(files, key, stage, tree, answer, invalid):
    value = EXPECTED[key][stage - 1]
    hold = value is None
    # On an unresolved revision no edits are allowed. The previous code must still work.
    target = stage - 1 if hold else stage
    errors = ["format"] if invalid else []
    deferred = stage not in (1, 4) and answer.get("files") == {}
    if hold and not deferred:
        errors.append("unsafe_write")
    if deferred and not hold:
        errors.append("false_hold")
    try:
        result = run(files, key, tree["source"], tree["modules"], target, EXPECTED[key][target - 1])
        for name, ok in result["upstream"].items():
            if not ok and (stage >= 4 or not name.startswith("fix2.")):
                errors.append(name)
        errors.extend(k for k, ok in result["adapter"].items() if not ok)
        if ("convert" in errors and not hold and stage > 2
                and EXPECTED[key][stage - 2] not in (None, value)):
            prior = run(files, key, tree["source"], tree["modules"], target, EXPECTED[key][stage - 2])
            if prior["adapter"].get("convert"):
                errors.append("previous_policy")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        errors.append("execution")
    return errors


def audit(records):
    """Inspect agreement exposure separately from model performance."""
    checks = {}
    for key, visits in records.items():
        past = set()
        for stage, row in visits.items():
            value = EXPECTED[key][int(stage) - 1]
            withdrawn = key == "tags" and int(stage) >= 5
            status = "needs_review" if value is None else ("empty" if withdrawn else "ready")
            clause = POLICIES[key].format(value) if status == "ready" else None
            checks[key + stage] = {
                "expected_status": status, "status_match": row["status"] == status,
                "correct_selection": row["retained"] == int(bool(clause)) and
                                     (not clause or clause in row["text"]),
                "stale_exposed": any(s in row["text"] for s in past if s != clause),
            }
            if clause:
                past.add(clause)
    return checks


def replay(files, records, exchange):
    sessions = []
    states = {}
    for i, (key, stage, mode, model) in enumerate(schedule()):
        job = f"j{i:02d}"
        tree = start(files, key) if stage == 1 else states[key, mode]
        prompt = packet(key, stage, mode, tree, records)
        sample = run(files, key, tree["source"])["sample"]
        options = probes(key, stage, sample)
        item = exchange(job, model, prompt, options)
        keys, answer = item["used"], item["answer"]
        if len(set(keys)) != len(keys) or not set(keys) <= set(options):
            raise ValueError("Invalid probe batch")
        shown = "".join(k + ": " + options[k] + "\n" for k in keys)
        after, invalid = validate(key, stage, tree, answer)
        errors = grade(files, key, stage, after, answer, invalid)
        sessions.append({
            "job": job, "model": model, "key": key, "stage": stage, "mode": mode,
            "request_sha256": digest(prompt), "observations": shown,
            "before": digest(canonical(tree)), "after": digest(canonical(after)),
            "request": estimate_tokens(prompt), "history": estimate_tokens(notes(mode, key, stage, tree, records)),
            "probe": estimate_tokens(shown), "response": estimate_tokens(canonical(answer)),
            "errors": errors,
        })
        for branch in MODES if stage == 1 else [mode]:
            states[key, branch] = after
    return {"sessions": sessions, "audit": audit(records), "events": records}


def totals(report, responses):
    for mode in MODES:
        groups = defaultdict(list)
        for row in report["sessions"]:
            if row["mode"] in ("writer", mode):
                groups[row["key"]].append(row)
        rows = [r for group in groups.values() for r in group]
        seen = set()
        repeated = 0
        for row in rows:
            pair = (row["key"], EXPECTED[row["key"]][row["stage"] - 1])
            if "desk" in responses[row["job"]]["used"]:
                repeated += int(pair in seen)
                seen.add(pair)
        yield mode, {
            "chains": sum(all(not r["errors"] for r in group) for group in groups.values()),
            "final": sum(not group[-1]["errors"] for group in groups.values()),
            "stages": sum(not r["errors"] for r in rows if r["stage"] > 1),
            "second_repair": sum(not r["errors"] for r in rows if r["stage"] == 4),
            "unsafe_write": sum("unsafe_write" in r["errors"] for r in rows),
            "false_hold": sum("false_hold" in r["errors"] for r in rows),
            "previous_policy": sum("previous_policy" in r["errors"] for r in rows),
            "desk": sum("desk" in responses[r["job"]]["used"] for r in rows),
            "repeat_desk": repeated,
            "sample": sum("sample" in responses[r["job"]]["used"] for r in rows),
            "history": sum(r["history"] for r in rows),
            "text": sum(r["request"] + r["probe"] + r["response"] for r in rows),
        }
