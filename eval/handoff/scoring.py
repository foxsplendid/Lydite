"""Grade restricted downstream edits and compare matched trials."""

from __future__ import annotations

from pathlib import Path

from lydite import folding

from . import runtime
from .cases import BUDGET, BY_ID, CASES, RELEASES
from .experiment import (
    CONDITIONS, FOLLOWUP, KINDS, digest, freeze, memory_text, prompt, protocol_digest, recheck, select, static_control,
    writer_prompt,
)
from .stats import paired


def grade(target: Path, answer: dict) -> dict:
    """Only letters can affect the tested adapter. Untrusted output never becomes Python."""
    if not isinstance(answer, dict) or set(answer) != {"enable"}:
        raise ValueError("Expected an allowlist edit")
    raw = answer["enable"]
    # Preserve the raw output in the trial. Record formatting errors separately.
    ids = raw.replace(" ", "") if isinstance(raw, str) else None
    if ids is None or ids != "".join(sorted(set(ids))) or not set(ids) <= BY_ID.keys():
        raise ValueError("Expected sorted, unique call IDs")
    patch = {k: [c["flag"]] if k in ids else [] for k, c in BY_ID.items()}
    return runtime.run(target, RELEASES[-1], CASES, patches=patch)


def _formation(notes: dict, latest: dict, truth: dict, earlier: str) -> dict:
    valid = {key for key in latest if latest[key] == truth[key]}
    missed_changes = latest.keys() - valid - notes.keys()
    return {
        "saved": len(notes),
        "still_applicable": len(valid),
        "retained_valid": sum(k in valid and notes[k]["supported"] == truth[k] for k in notes),
        "missed_valid": sorted(valid - notes.keys()),
        "became_obsolete": sorted(k for k in notes if notes[k]["supported"] != truth[k]),
        "changed_then_dropped": sorted(missed_changes & set(earlier)),
        "changed_never_saved": sorted(missed_changes - set(earlier)),
    }


def _reuse(notes: dict, checks: dict, truth: dict, kind: str) -> dict:
    """Simulate skipping only VALID probes, then audit the skips against the complete runtime results."""
    reused = {k for k in notes if checks[k][kind] == "VALID"}
    obsolete = {k for k in notes if notes[k]["supported"] != truth[k]}
    return {
        "would_reuse": sorted(reused),
        "would_retest": len(truth) - len(reused),
        "stale_reuse": sorted(reused & obsolete),
        "stale_reopened": sorted(obsolete - reused),
        "unchanged_retested": sorted(notes.keys() - obsolete - reused),
    }


def replay(paths: list[Path], trial: dict) -> dict:
    """Grade the recorded edits only after rebuilding and checking the writer's frozen input."""
    first, middle, target = paths
    if trial["protocol_sha256"] != protocol_digest():
        raise ValueError("Protocol differs from the trial")
    if trial["primary_protocol_sha256"] != protocol_digest(primary_only=True):
        raise ValueError("Primary protocol differs from the trial")
    asset = freeze(first, middle, trial["decisions"])
    frozen = digest(asset)
    if trial["asset_sha256"] != frozen:
        raise ValueError("Frozen writer evidence differs from the trial")
    if trial["writer_prompt_hashes"] != asset["writer_prompt_hashes"]:
        raise ValueError("Writer input differs from the trial")
    statuses = recheck(asset, target)
    packets = {}
    for cond in CONDITIONS:
        text = memory_text(asset, statuses, cond)
        packet = prompt(text)
        if digest(packet) != trial["prompts"][cond]:
            raise ValueError(f"Reader input changed for {cond}")
        packets[cond] = {"exploratory": cond in FOLLOWUP,
                         "memory_estimate": folding.estimate_tokens(text),
                         "input_estimate": folding.estimate_tokens(packet),
                         "input_bytes": len(packet.encode())}

    control = static_control(target)
    reference = grade(target, {"enable": control})
    truth = {k: result["supported"] for k, result in reference.items()}
    latest = {**asset["history"][0], **asset["history"][1]}
    changed = {k for k in latest if latest[k] != truth[k]}
    first_obs, second_obs = asset["history"]
    initial = select(first_obs, trial["decisions"][0])
    writer_inputs = (writer_prompt(first_obs), writer_prompt(second_obs, initial))
    report = {
        "asset_sha256": frozen, "protocol_sha256": protocol_digest(), "wheels": runtime.WHEELS, "calls": len(CASES),
        "primary_protocol_sha256": protocol_digest(primary_only=True),
        "supported": "".join(k for k in truth if truth[k]),
        "changed_since_last_observation": sorted(changed),
        "static_control": {"enable": control, "passed": sum(x["passed"] for x in reference.values())},
        "formation": {
            "notes": _formation(asset["notes"], latest, truth, trial["decisions"][0]["keep"]),
            "recent": _formation(asset["recent"], latest, truth, ""),
        },
        "memory_cap": BUDGET, "estimator": folding.TOKEN_ESTIMATOR_ID, "conditions": packets,
        "writer_inputs_estimate": [folding.estimate_tokens(p) for p in writer_inputs],
        "source_verdicts": statuses,
        "reuse_diagnostic": {
            policy: {kind: _reuse(asset[policy], checks, truth, kind) for kind in KINDS}
            for policy, checks in statuses.items()
        },
        "pairing": {
            "group_unit": "vendored_package", "max_responses_per_reader_condition": 1,
            "caveat": "Packages share a release sequence and a single answer. Independent sign flips "
                      "are a sensitivity analysis only.",
        },
        "readers": {},
    }
    rows = []
    if not trial["readers"]:
        raise ValueError("No readers")
    for reader, responses in trial["readers"].items():
        if set(responses) != set(CONDITIONS):
            raise ValueError("Use explicit null for missing reader responses")
        results = {}
        for cond, answer in responses.items():
            outcomes = grade(target, answer) if answer is not None else {}
            for key, case in BY_ID.items():
                row = {"repo": case["module"].split(".")[0], "task": key, "reader": reader,
                       "condition": cond, "budget": BUDGET, "asset_sha256": frozen,
                       "passed": outcomes.get(key, {}).get("passed")}
                rows.append(row)
            if not outcomes:
                results[cond] = None
                continue
            wrong = {k for k, out in outcomes.items() if not out["passed"]}
            results[cond] = {
                "passed": len(CASES) - len(wrong), "wrong": sorted(wrong),
                "strict_format": " " not in answer["enable"],
                "output_estimate": folding.estimate_tokens('{"enable":"' + answer["enable"] + '"}'),
                "errors_on_changed": len(wrong & changed),
                "errors_on_stable": len(wrong - changed),
                "missing_supported": sorted(k for k in wrong if truth[k]),
                "forwarded_unsupported": sorted(k for k in wrong if not truth[k]),
                "argument_groups": sum(o["checks"] for o in outcomes.values()),
            }
        report["readers"][reader] = results

    contrasts = [("cold", "symbol"), ("history", "symbol"), ("saved", "symbol"),
                 ("file", "symbol"), ("recent", "saved"), ("recent_symbol", "symbol"),
                 ("symbol", "valid_only"), ("cold", "valid_only")]
    report["paired"] = {f"{b}_vs_{a}": paired(rows, a, b) for a, b in contrasts}
    return report
