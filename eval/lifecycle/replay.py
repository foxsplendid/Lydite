"""Reconstruct the model-visible packets and run only reviewed recorded patches."""

import json

from lydite.folding import estimate_tokens

from .cases import CASES
from .checks import calibrate, check
from .history import histories, history
from .protocol import GROUPS, adapter, apply, digest, packet, schedule


def replay(files, exchange):
    recovered = histories()
    calibration = {k: calibrate(k, f["base"], f["fix"]) for k, f in files.items()}
    base = {k: f["base"] for k, f in files.items()}
    patched, summaries, initial, ledger = {}, {}, {}, []
    for i, (group, mode, model) in enumerate(schedule()):
        job = f"s{i:02d}"
        keys = GROUPS[group]
        writing = mode == "writer"
        if not writing and not all(k in patched for k in keys):
            continue
        notes = {}
        for k in keys:
            if mode in ("writer", "history"):
                notes[k] = history(k)
            elif mode == "resume":
                notes[k] = recovered[k][0]
            elif mode == "summary":
                notes[k] = summaries[k]
            else:
                notes[k] = ""
        prompt = packet(group, mode, base if writing else patched, notes)
        answer = exchange(job, model, prompt)
        if answer is None:
            continue
        if set(answer) != set(keys):
            raise ValueError(f"Unexpected packet keys in {job}")
        row = {"job": job, "model": model, "mode": mode, "prompt_sha256": digest(prompt),
               "visible": estimate_tokens(prompt) + estimate_tokens(json.dumps(answer, sort_keys=True)),
               "tasks": {}}
        for k in keys:
            try:
                if writing:
                    patched[k] = apply(k, base[k], answer[k])
                    summaries[k] = answer[k]["summary"]
                    failed, count = check(k, patched[k])
                else:
                    failed, count = check(k, patched[k], adapter(k, answer[k]))
            except (ValueError, KeyError, TypeError, SyntaxError) as exc:
                if writing:
                    patched[k], summaries[k] = base[k], ""
                failed, count = ["invalid_" + type(exc).__name__], 0
            if writing:
                initial[k] = not failed
            case = CASES[k]
            row["tasks"][k] = {
                "tree": digest(patched[k]), "failed": failed, "checks": count,
                "pass": initial[k] and not failed,
                "history": estimate_tokens(notes[k]),
                "old_literal": case.event in ("replace", "withdrawn", "completed") and case.original in notes[k],
            }
        ledger.append(row)
    return {"controls": calibration, "host": {k: v[1] for k, v in recovered.items()}, "sessions": ledger}
