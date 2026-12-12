"""Replay bounded draft selection before scoring against the unseen third release."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile

from eval.history_transfer import call
from lydite import anchors, invalidation, store

from . import experiment as ex, runtime
from .cases import BY_ID, CAPACITY, CASES, RELEASES
from .scoring import _formation, _reuse


def _candidate(key: str, supported: bool, release: str = "") -> dict:
    case = BY_ID[key]
    scope = f"pip {release} " if release else ""
    return {
        "kind": "fact", "name": key.lower(), "origin": "tool_verified", "text": scope + ex._trace({key: supported}),
        "anchors": [{"anchor_kind": "symbol_ast", "rel_path": ex._module_path(case), "selector": [case["symbol"]]}],
    }


def _checkpoint(home: Path, batch: int, observed: dict, prior: dict, *, scoped: bool = False) -> tuple[dict, dict]:
    keys = list(observed)
    fresh = [_candidate(k, observed[k], RELEASES[batch] if scoped else "") for k in keys]
    old = {note["id"]: k for k, note in prior.items()}
    plan = call(home, "plan_fold", {
        "project": "upgrade", "capacity": CAPACITY, "candidate_entries": fresh, "retained_ids": list(old),
    })["structuredContent"]
    indices, retained = plan["selected_indices"], plan["retained_ids"]
    if (len(indices) + len(retained) > CAPACITY or not set(retained) <= old.keys()
            or any(type(i) is not int or not 0 <= i < len(keys) for i in indices)):
        raise ValueError("Out-of-budget or unavailable selection")
    keep = [(keys[i], plan["candidates"][i]["id"]) for i in indices] + [(old[eid], eid) for eid in retained]
    if len(dict(keep)) != len(keep):
        raise ValueError("Duplicate selection for a single call")
    if indices:
        result = call(home, "fold_context", {
            "project": "upgrade", "task_id": "forwarding", "fold_key": f"batch-{batch}",
            "session": f"writer-{batch}", "boundary_kind": "budget_watermark",
            "summary": "Observed support for optional keywords.", "candidate_entries": [fresh[i] for i in indices],
        })["structuredContent"]
        if [item["id"] for item in result["proposed_entries"]] != [eid for _, eid in keep[:len(indices)]]:
            raise ValueError("Fold did not persist the selected drafts")

    notes = {}
    for key, eid in keep:
        entry = call(home, "get_entry", {"id": eid})["structuredContent"]["entry"]
        supported = observed[key] if key in observed else prior[key]["supported"]
        sampled = prior[key]["batch"] if eid in old else batch
        expected = _candidate(key, supported, RELEASES[sampled] if scoped else "")
        if entry["state"] != "draft" or entry["name"] != expected["name"] or entry["text"] != expected["text"]:
            raise ValueError("A draft differs from the latest available observation")
        anchor, = entry["anchors"]
        if any(anchor[field] != value for field, value in expected["anchors"][0].items()):
            raise ValueError("Unexpected source binding")
        evidence = {k: v for k, v in anchor.items() if k not in ("repo_root", "verified_at")}
        # An identical entry ID can be proposed again. Its original grounding must survive.
        if eid in old:
            if evidence != prior[key]["anchors"]["symbol_ast"]:
                raise ValueError("A repeated draft was rebound")
            notes[key] = prior[key]
        else:
            notes[key] = {"id": eid, "batch": batch, "supported": supported, "anchors": {"symbol_ast": evidence}}

    return notes, {
        "kept": "".join(sorted(notes)), "fresh": "".join(keys[i] for i in indices),
        "retained": "".join(old[eid] for eid in retained),
        "candidate_reasons": {k: row["reason"] for k, row in zip(keys, plan["candidates"], strict=True)},
        "prior_reasons": {old[eid]: row["reason"] for eid, row in zip(old, plan["prior"], strict=True)},
    }


def freeze(first: Path, middle: Path, *, scoped: bool = False) -> dict:
    """Only planned draft IDs and new observations cross the checkpoint boundary."""
    with tempfile.TemporaryDirectory(prefix="handoff-plan-") as tmp:
        home, repo = Path(tmp) / "memory", Path(tmp) / "src"
        repo.mkdir()
        store.init_store(home)
        store.register_project(home, "upgrade", repo)
        notes, rounds = {}, []
        for batch, path in enumerate((first, middle)):
            # Replace even modules outside the second smoke batch before checking old drafts.
            ex._materialize(path, RELEASES[batch], repo, "".join(BY_ID))
            notes, audit = _checkpoint(home, batch, ex.observe(path, batch), notes, scoped=scoped)
            rounds.append(audit)
        return {"notes": notes, "rounds": rounds, "capacity": CAPACITY}


def replay(first: Path, middle: Path, target: Path) -> dict:
    planned = freeze(first, middle)
    scoped = freeze(first, middle, scoped=True)
    trial = json.loads(Path(__file__).with_name("trial.json").read_text(encoding="utf-8"))
    baseline = ex.freeze(first, middle, trial["decisions"])
    if ex.digest(baseline) != trial["asset_sha256"] or ex.protocol_digest() != trial["protocol_sha256"]:
        raise ValueError("Baseline evidence or protocol changed")
    groups = {"planned": planned["notes"], "scoped": scoped["notes"],
              "notes": baseline["notes"], "recent": baseline["recent"]}
    earlier = {"planned": planned["rounds"][0]["kept"], "scoped": scoped["rounds"][0]["kept"],
               "notes": trial["decisions"][0]["keep"], "recent": ""}
    latest = {**baseline["history"][0], **baseline["history"][1]}
    report = {
        "capacity": CAPACITY, "rounds": planned["rounds"], "planned_sha256": ex.digest(planned),
        "scoped_rounds": scoped["rounds"], "scoped_sha256": ex.digest(scoped),
        "baseline_sha256": trial["asset_sha256"], "formation": {}, "reuse_diagnostic": {},
    }

    # All writer policies are frozen before any target source or test result is available.
    truth = {k: row["supported"] for k, row in runtime.run(target, RELEASES[2], CASES).items()}
    with tempfile.TemporaryDirectory(prefix="handoff-audit-") as tmp:
        ex._materialize(target, RELEASES[2], Path(tmp), "".join(BY_ID))
        cache = anchors.VerificationCache()
        for policy, notes in groups.items():
            checks = {}
            for key, note in notes.items():
                anchor = note["anchors"]["symbol_ast"]
                verdict = invalidation.verify_anchor_detailed({**anchor, "repo_root": tmp}, [tmp], cache=cache)
                checks[key] = {"symbol_ast": verdict["verdict"]}
            report["formation"][policy] = _formation(notes, latest, truth, earlier[policy])
            report["reuse_diagnostic"][policy] = _reuse(notes, checks, truth, "symbol_ast")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path, metavar="OLD")
    parser.add_argument("middle", type=Path, metavar="MID")
    parser.add_argument("target", type=Path, metavar="TARGET")
    args = parser.parse_args()
    print(json.dumps(replay(args.first, args.middle, args.target), sort_keys=True, indent=2))
