"""Challenge source-only reuse with Unicode behavior across trusted local Python installations."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

# Use the same inputs on every runtime, including two ASCII controls.
POINTS = (0x61, 0x2D, 0x1C8A, 0x11F04, 0x10D70, 0x1E4D0, 0x1C89, 0x16EA0)
SYMBOLS = {"re": "fullmatch", "string": "capwords"}


def _probe() -> None:
    import re
    import string

    # The isolated worker has no project path or site packages.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from lydite.runtime_manifest import build_manifest

    calls = {"re": lambda s: bool(re.fullmatch(r"\w+", s)), "string": lambda s: string.capwords(s) != s}
    modules = {m.__name__: Path(m.__file__).read_bytes().decode("utf-8") for m in (re, string)}
    # Category is independent metadata. A case mapping can change within a category.
    runtime = build_manifest(points=POINTS)
    results = {name: {f"U+{p:04X}": check(chr(p)) for p in POINTS} for name, check in calls.items()}
    print(json.dumps({"runtime": runtime, "modules": modules, "observations": results}))


def _observe(executable: Path, root: Path) -> dict:
    root.mkdir()
    result = subprocess.run(
        [str(executable.resolve(strict=True)), "-I", "-S", "-B", str(Path(__file__).resolve()), "--probe"],
        cwd=root, env={"HOME": str(root), "TMPDIR": str(root), "USERPROFILE": str(root)},
        text=True, capture_output=True, timeout=30, check=True,
    )
    report = json.loads(result.stdout)
    modules = report.pop("modules")
    hashes = {}
    for name in SYMBOLS:
        source = modules[name].encode("utf-8")
        (root / f"{name}.py").write_bytes(source)
        hashes[name] = hashlib.sha256(source).hexdigest()
    (root / "runtime.json").write_text(json.dumps(report["runtime"]), encoding="utf-8")
    return {**report, "module_sha256": hashes}


def _score(frame: dict, failures: dict, current: dict) -> dict:
    outcomes = {}
    for group in ("active", "retest_needed", "unknown"):
        for item in frame[group + "_dead_ends"]:
            name = item["hypothesis"]
            if name in outcomes:
                raise ValueError("Duplicate failure in the continuation frame")
            outcomes[name] = group
    if failures.keys() != outcomes.keys():
        raise ValueError("Unexpected or truncated continuation frame")
    return {code: {"status": outcomes[name], "changed": current[code]} for name, code in failures.items()}


def compare(before: Path, after: Path) -> dict:
    from eval.history_transfer import call
    from lydite import store

    with tempfile.TemporaryDirectory(prefix="handoff-behavior-") as tmp:
        home, repo, updated = (Path(tmp) / name for name in ("memory", "src", "updated"))
        source = _observe(before, repo)
        store.init_store(home)
        store.register_project(home, "unicode", repo)
        tasks = {}
        for module, symbol in SYMBOLS.items():
            rel = module + ".py"
            function = {"anchor_kind": "symbol_ast", "rel_path": rel, "selector": [symbol]}
            data = {"anchor_kind": "config_key", "rel_path": "runtime.json", "selector": ["unicode"]}
            goal = "matches a word" if module == "re" else "changes case"
            failures = {f"{module}.{symbol} {goal} for {code}": code
                        for code, result in source["observations"][module].items() if not result}
            policies = {"file": [], "symbol": [], "symbol_unicode": [], "symbol_category": []}
            for name, code in failures.items():
                failure = {"hypothesis": name, "failure_evidence": "Probe returned false."}
                category = {**data, "selector": ["categories", code]}
                policies["file"].append({**failure, "anchors": [{"anchor_kind": "file_blob", "rel_path": rel}]})
                policies["symbol"].append({**failure, "anchors": [function]})
                policies["symbol_unicode"].append({**failure, "anchors": [function, data]})
                policies["symbol_category"].append({**failure, "anchors": [function, category]})
            for policy, dead_ends in policies.items():
                task = f"{module}-{policy}"
                tasks[task] = (module, policy, failures)
                call(home, "fold_context", {
                    "project": "unicode", "task_id": task, "fold_key": task, "session": "probe",
                    "boundary_kind": "dead_end_abandoned", "summary": "Observed text handling.",
                    "dead_ends": dead_ends,
                })

        target = _observe(after, updated)
        for name in ("runtime.json", "re.py", "string.py"):
            (repo / name).write_bytes((updated / name).read_bytes())
        audit = {}
        for task, (module, policy, failures) in tasks.items():
            frame = call(home, "get_continuation_frame", {
                "project": "unicode", "task_id": task, "max_tokens": 2000,
            })["structuredContent"]
            audit.setdefault(policy, {})[module] = _score(frame, failures, target["observations"][module])
        counts = {}
        for policy, modules in audit.items():
            rows = [item for table in modules.values() for item in table.values()]
            counts[policy] = {
                "failures": len(rows),
                "stale_blocks": sum(r["changed"] and r["status"] == "active" for r in rows),
                "reopened": sum(r["changed"] and r["status"] == "retest_needed" for r in rows),
                "unnecessary_retests": sum(not r["changed"] and r["status"] == "retest_needed" for r in rows),
                "still_valid_retained": sum(not r["changed"] and r["status"] == "active" for r in rows),
                "unknown": sum(r["status"] == "unknown" for r in rows),
            }
        return {"before": source, "after": target, "audit": audit, "counts": counts}


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        _probe()
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("before", type=Path)
        parser.add_argument("after", type=Path)
        args = parser.parse_args()
        print(json.dumps(compare(args.before, args.after), sort_keys=True, indent=2))
