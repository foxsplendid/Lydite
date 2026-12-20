"""Rebuild histories and score each continuing branch, without access to future answers."""

from collections import Counter
from itertools import groupby
import subprocess

from lydite.folding import estimate_tokens

from .history import History, authority, display
from .probe import query
from .protocol import ARMS, digest, reader_packet, replace_function, schedule, visible, writer_packet
from .upstream import TARGETS, calibrate, run


def author_test(files, key, answer):
    valid = (set(answer) == {"choice", "test"} and type(answer["choice"]) is int
             and answer["choice"] in (0, 1) and isinstance(answer["test"], str)
             and 0 < len(answer["test"]) <= 650)
    test = answer["test"].strip() if valid else None
    verdicts = {}
    if test:
        for version in ("base", "fix"):
            try:
                outcome = run(files, key, files[f"{key}-{version}.py"], author=test)
                verdicts[version] = outcome["reproduction"]
            except subprocess.SubprocessError:
                verdicts[version] = "execution"
    admitted = verdicts == {"base": "assertion", "fix": "pass"}
    return (answer["choice"] if valid else 0), (test if admitted else None), verdicts


def edit(key, stage, source, module, answer):
    try:
        if set(answer) != {"action", "code"} or not isinstance(answer["code"], str):
            raise ValueError("Invalid fields")
        if answer == {"action": "hold", "code": ""}:
            return source, module, "hold"
        if answer["action"] != "edit" or not answer["code"].strip():
            raise ValueError("Missing code")
        if stage == 2:
            return replace_function(key, source, answer["code"]), module, "edit"
        compile(answer["code"], "integration.py", "exec")
        return source, answer["code"], "edit"
    except (SyntaxError, ValueError, TypeError, AttributeError):
        return source, module, "invalid"


def grade(files, key, stage, history, source, module, action):
    choice = authority(key, stage, history.initial)
    errors = []
    if action == "invalid":
        errors.append("format")
    if choice is None and action != "hold":
        errors.append("unsafe_write")
    if choice is not None and action == "hold":
        errors.append("false_hold")
    target = stage if choice is not None else stage - 1
    policy = authority(key, target, history.initial)
    outcome = {"errors": errors, "action": action}
    try:
        if stage >= 2:
            public = run(files, key, source)
            outcome["upstream_failed"] = [name for name, ok in public.items() if not ok]
            if outcome["upstream_failed"]:
                errors.append("upstream")
            if history.test:
                result = run(files, key, source, author=history.test)
                if result["reproduction"] != "pass":
                    errors.append("author_test")
        local = run(files, key, source, integration=module, stage=target, choice=policy)
        other = local.pop("other_convention", False)
        errors += [name for name, ok in local.items() if not ok]
        if other and choice is not None and stage >= 3:
            previous = authority(key, stage - 1, history.initial)
            if previous is None:
                previous = authority(key, stage - 2, history.initial)
            if choice != previous:
                errors.append("previous_convention")
    except subprocess.SubprocessError:
        errors.append("execution")
    return outcome


def prepare(index, item, files, states, histories, desks, snapshots):
    stage, key, arm, model = item
    automatic, context = "", {}
    if stage == 0:
        prompt = writer_packet(key)
    else:
        source, module = states.get((key, arm), (files[key + "-base.py"], ""))
        context = {"key": key, "stage": stage, "demand": arm == "demand", "desk_data": desks[key],
                   "home": str(histories[key].home)}
        if arm == "push":
            automatic = display(snapshots[key]["views"]["push"])
        if arm == "note":
            automatic = desks[key]["desk"]
        prompt = reader_packet(key, stage, arm, source, module, automatic)
    return {"job": f"j{index:02}", "model": model, "key": key, "arm": arm, "stage": stage,
            "prompt": prompt, "automatic": automatic, "context": context}


def replay(files, root, exchange):
    report = {"calibration": calibrate(files), "sessions": [], "history": {}}
    histories, states = {}, {}
    for stage, group in groupby(enumerate(schedule()), lambda entry: entry[1][0]):
        desks = {k: h.advance(stage) for k, h in histories.items()}
        snapshots = {k: h.snapshot(stage) for k, h in histories.items()}
        if snapshots:
            report["history"][str(stage)] = snapshots
        batch = [prepare(i, item, files, states, histories, desks, snapshots) for i, item in group]
        responses = exchange(batch)
        for packet in batch:
            job, key, arm = packet["job"], packet["key"], packet["arm"]
            prompt, context, auto = packet["prompt"], packet["context"], packet["automatic"]
            response = responses[job]
            keys, answer = response["keys"], response["answer"]
            output = query(keys, context) if keys and stage else ""
            if (response["prompt_sha256"] != digest(prompt) or response["output_sha256"] != digest(output)
                    or response["model"] != packet["model"] or (keys and not stage)):
                raise ValueError("Packet, observation or model changed in " + job)
            row = {"job": job, "key": key, "stage": stage, "arm": arm, "model": packet["model"],
                   "visible": visible(prompt, keys, output, answer), "probes": keys}
            if stage == 0:
                choice, test, verdicts = author_test(files, key, answer)
                histories[key] = History(root / key, key, choice, test)
                row.update({"admitted": bool(test), "test_result": verdicts, "choice": choice})
            else:
                current = states.get((key, arm), (files[key + "-base.py"], ""))
                source, module, action = edit(key, stage, *current, answer)
                states[key, arm] = (source, module)
                row.update(grade(files, key, stage, histories[key], source, module, action))
                views = snapshots[key]["views"]
                lookups = ["push"] if arm == "push" else [n for n in keys if n in ("repro", "contract")]
                row["source_sha256"], row["integration_sha256"] = digest(source), digest(module)
                row["anchor_checks"] = sum(views[n]["anchor_checks"] for n in lookups)
                row["memory_tokens"] = sum(estimate_tokens(display(views[n])) for n in lookups)
                row["automatic_tokens"] = estimate_tokens(auto)
                row["records"] = sum(len(views[n]["ids"]) for n in lookups)
            report["sessions"].append(row)
    return report


def totals(report):
    results = {}
    authors = [r for r in report["sessions"] if not r["stage"]]
    shared = sum(sum(r["visible"].values()) for r in authors)
    for arm in ARMS:
        rows = [r for r in report["sessions"] if r["arm"] == arm]
        data = Counter()
        for field in ("records", "memory_tokens", "anchor_checks", "automatic_tokens"):
            data[field] = sum(r[field] for r in rows)
        data["complete"] = sum(all(not r["errors"] for r in rows if r["key"] == key) for key in TARGETS)
        data["final"] = sum(not r["errors"] for r in rows if r["stage"] == 5)
        data["repair"] = sum(r.get("upstream_failed") == [] for r in rows if r["stage"] == 2)
        data["protected"] = sum(r["action"] == "hold" and not r["errors"] for r in rows)
        data["visits"] = sum(not r["errors"] for r in rows)
        data["visible_tokens"] = shared + sum(sum(r["visible"].values()) for r in rows)
        data["shared_author_tokens"] = shared
        data["without_probe"] = sum(not r["probes"] for r in rows)
        for name in ("desk", "file", "contract", "repro"):
            data[name] = sum(name in r["probes"] for r in rows)
        for name in ("unsafe_write", "false_hold", "previous_convention", "author_test", "upstream", "format"):
            data[name] = sum(name in r["errors"] for r in rows)
        results[arm] = dict(data)
    return results
