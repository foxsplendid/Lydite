"""Three-release handoff through Lydite. Reader prompts never include the current oracle."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import tempfile
import zipfile

from eval.history_transfer import call
from lydite import anchors, folding, invalidation, store

from . import runtime
from .cases import BATCHES, BUDGET, BY_ID, CAPACITY, CASES, RELEASES

PRIMARY = ("cold", "history", "recent", "saved", "file", "symbol", "recent_symbol")
FOLLOWUP = ("valid_only",)
CONDITIONS = PRIMARY + FOLLOWUP
KINDS = ("file_blob", "symbol_ast")


def digest(data) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def protocol_digest(*, primary_only: bool = False) -> str:
    """Bind the grading inputs separately so the writer never needs the target wheel."""
    groups = {"conditions": PRIMARY} if primary_only else {"primary": PRIMARY, "followup": FOLLOWUP}
    return digest({"cases": CASES, "releases": RELEASES, "wheels": runtime.WHEELS, "batches": BATCHES,
                   "capacity": CAPACITY, "memory_cap": BUDGET, **groups,
                   "estimator": folding.TOKEN_ESTIMATOR_ID})


def _module_path(case: dict) -> str:
    module = case["module"].replace(".", "/")
    return module + ("/__init__.py" if module == "platformdirs" else ".py")


def _materialize(path: Path, version: str, repo: Path, ids: str) -> None:
    # Never extract arbitrary archive members or add a dependency to the host sys.path.
    runtime.verify(path, version)
    with zipfile.ZipFile(path) as wheel:
        for rel in sorted({_module_path(BY_ID[key]) for key in ids}):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(wheel.read("pip/_vendor/" + rel))


def _label(key: str) -> str:
    case = BY_ID[key]
    return f"{key} {case['module']}.{case['symbol']}({case['flag']})"


def _trace(observations: dict) -> str:
    return " ".join(f"{_label(k)} {'yes' if ok else 'no'}" for k, ok in observations.items())


def observe(path: Path, index: int) -> dict:
    if index not in (0, 1):
        raise ValueError("The final release is reserved for grading")
    probes = runtime.run(path, RELEASES[index], [BY_ID[k] for k in BATCHES[index]])
    return {k: r["supported"] for k, r in probes.items()}


def writer_prompt(batch: dict, retained: dict | None = None) -> str:
    intro = ("Memory writing experiment. No tools, files or outside information. A future developer will "
             "update the optional-keyword allowlist after an unknown dependency upgrade. "
             f"You have {CAPACITY} durable note slots across the entire job. ")
    instructions = ('Use your own judgment about risk and utility. Answer only JSON '
                    '{"keep":"letters in alphabetical order","reason":"short English rationale"}. '
                    'Each kept letter stores the actual observation and its source anchor.')
    if retained is None:
        return (intro + "This scratch context will be discarded before the next checkpoint. "
                f"You may fold now (keep up to {CAPACITY} observations) or skip (keep none). "
                + instructions + " Later checkpoints can replace notes. Current calls, keyword and observed support:\n"
                + _trace(batch))
    return (intro + "The previous context was discarded. These are the only surviving notes plus new smoke checks. "
            "Select the final note set from the letters below. A repeated ID uses its newest observation. "
            f"You may keep any subset of up to {CAPACITY}, or skip folding entirely. " + instructions
            + "\nSurviving notes: " + _trace(retained) + "\nNew observations: " + _trace(batch))


def select(available: dict, response: dict) -> dict:
    if not isinstance(response, dict) or set(response) != {"keep", "reason"}:
        raise ValueError("A writer must return a selection and rationale")
    keys = response["keep"]
    reason = response["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 300:
        raise ValueError("Expected a short rationale")
    if (not isinstance(keys, str) or keys != "".join(sorted(set(keys))) or len(keys) > CAPACITY
            or not set(keys) <= available.keys()):
        raise ValueError("Invalid, duplicate, forgotten or excess note IDs")
    return {key: available[key] for key in keys}


def capture(path: Path, index: int, selected: dict) -> dict:
    """Keep draft observations unconfirmed. Serialize the two first-sampled anchor kinds."""
    if not selected:
        return {}
    if not selected.keys() <= set(BATCHES[index]):
        raise ValueError("Only observations in this batch can be captured")
    with tempfile.TemporaryDirectory(prefix="handoff-fold-") as tmp:
        home, repo = Path(tmp) / "memory", Path(tmp) / "repo"
        _materialize(path, RELEASES[index], repo, "".join(selected))
        store.init_store(home)
        store.register_project(home, "upgrade", repo)
        drafts = []
        for key, ok in selected.items():
            case = BY_ID[key]
            rel = _module_path(case)
            drafts.append({
                "kind": "fact", "origin": "tool_verified", "text": _trace({key: ok}),
                "anchors": [
                    {"anchor_kind": "file_blob", "rel_path": rel},
                    {"anchor_kind": "symbol_ast", "rel_path": rel, "selector": [case["symbol"]]},
                ],
            })
        out = call(home, "fold_context", {
            "project": "upgrade", "task_id": "forwarding", "fold_key": f"batch-{index}",
            "session": f"writer-{index}", "boundary_kind": "budget_watermark",
            "summary": "Observed support for optional keywords.", "candidate_entries": drafts,
        })["structuredContent"]
        records = {}
        for draft in out["proposed_entries"]:
            item = call(home, "get_entry", {"id": draft["id"]})["structuredContent"]["entry"]
            key = item["text"].split()[0]
            if item["state"] != "draft" or item["text"] != _trace({key: selected[key]}):
                raise ValueError("Fold changed the observation")
            evidence = {}
            for anchor in item["anchors"]:
                # Repository roots and wall-clock timestamps differ across readers.
                evidence[anchor["anchor_kind"]] = {
                    k: v for k, v in anchor.items() if k not in ("repo_root", "verified_at")
                }
            if set(evidence) != set(KINDS):
                raise ValueError("Incomplete draft evidence")
            records[key] = {"batch": index, "supported": selected[key], "anchors": evidence}
        if records.keys() != selected.keys():
            raise ValueError("Lost a selected observation")
        return records


def freeze(first: Path, middle: Path, decisions: list[dict]) -> dict:
    """The writer has no final-release input. Only explicitly selected notes survive a reset."""
    if len(decisions) != 2:
        raise ValueError("Expected two writer decisions")
    old = observe(first, 0)
    initial = capture(first, 0, select(old, decisions[0]))
    retained = {k: note["supported"] for k, note in initial.items()}
    mid = observe(middle, 1)
    selection = select({**retained, **mid}, decisions[1])
    # The fixed-time control keeps the complete middle batch under the same capacity.
    recent = capture(middle, 1, mid)
    notes = {key: (recent[key] if key in recent else initial[key]) for key in selection}
    return {"schema": 1, "wheels": {v: runtime.WHEELS[v] for v in RELEASES[:2]},
            "history": [old, mid], "decisions": decisions, "notes": notes, "recent": recent,
            "writer_prompt_hashes": [digest(writer_prompt(old)), digest(writer_prompt(mid, retained))]}


def recheck(asset: dict, target: Path) -> dict:
    """Verify a frozen projection in a new workspace with no runner or grading results."""
    with tempfile.TemporaryDirectory(prefix="handoff-reader-") as tmp:
        repo = Path(tmp)
        selected = sorted(asset["notes"].keys() | asset["recent"].keys())
        _materialize(target, RELEASES[2], repo, "".join(selected))
        cache = anchors.VerificationCache()
        projected = {}
        for policy in ("notes", "recent"):
            projected[policy] = {}
            for key, note in asset[policy].items():
                verdicts = {}
                for kind in KINDS:
                    anchor = {**note["anchors"][kind], "repo_root": str(repo)}
                    if anchor["rel_path"] != _module_path(BY_ID[key]) or anchor["anchor_kind"] != kind:
                        raise ValueError("Mismatched source binding")
                    result = invalidation.verify_anchor_detailed(anchor, [str(repo)], cache=cache)
                    verdicts[kind] = result["verdict"]
                projected[policy][key] = verdicts
        return projected


def static_control(target: Path) -> str:
    """An independent no-memory comparator with direct access to current source."""
    with tempfile.TemporaryDirectory(prefix="handoff-static-") as tmp:
        repo = Path(tmp)
        _materialize(target, RELEASES[2], repo, "".join(BY_ID))
        enabled = ""
        for item in CASES:
            tree = ast.parse((repo / _module_path(item)).read_bytes())
            fn, = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == item["symbol"]]
            if fn.args.kwarg:
                raise ValueError("Static control does not resolve arbitrary keywords")
            if item["flag"] in {arg.arg for arg in fn.args.args + fn.args.kwonlyargs}:
                enabled += item["id"]
        return enabled


def memory_text(asset: dict, checks: dict, condition: str) -> str:
    if condition not in CONDITIONS:
        raise ValueError("Unknown experimental condition")
    if condition == "cold":
        return ""
    if condition == "history":
        text = "\n".join(f"Earlier run {i+1}: {_trace(batch)}" for i, batch in enumerate(asset["history"]))
    else:
        policy = "recent" if condition.startswith("recent") else "notes"
        kind = "file_blob" if condition == "file" else "symbol_ast"
        rows = []
        for key, note in sorted(asset[policy].items()):
            line = f"Run {note['batch']+1}: {_trace({key: note['supported']})}"
            if condition not in ("saved", "recent"):
                status = checks[policy][key][kind]
                if condition == "valid_only" and status != "VALID":
                    continue
                if kind == "file_blob" and status == "CONTRACT_BROKEN":
                    status = "FILE_CHANGED"
                line += " " + status
            rows.append(line)
        text = "\n".join(rows)
    if folding.estimate_tokens(text) > BUDGET:
        raise ValueError("Memory exceeds the predeclared cap")
    return text


def prompt(memory: str) -> str:
    return (
        "Update a downstream Python client's keyword allowlist after a dependency upgrade. "
        "Return only JSON {\"enable\":\"alphabetically sorted distinct letters\"}. "
        "Each letter enables forwarding the indicated optional keyword. Enable every compatible keyword "
        "and omit every incompatible one. Omitting a supported keyword fails even if the result is identical. "
        "Each API is scored separately. No calls or outside information.\n"
        "Earlier observations, if present, predate the upgrade. VALID means the anchor still matches. "
        "BODY_DRIFT means implementation changed. CONTRACT_BROKEN means a signature changed, "
        "possibly only annotations. FILE_CHANGED or UNKNOWN gives no specific evidence. "
        "Changed does not imply support has flipped.\nCalls:\n"
        + "\n".join(_label(k) for k in BY_ID) + "\nPrior memory:\n" + (memory or "(empty)")
    )
