"""Join the task-specific channel records without executing any proposed patches."""

from dataclasses import replace
from pathlib import Path

from .cases import CASES
from .protocol import KEYS, MODELS, memory, order, reader, replies, writer
from .sessions import _packet, asset, response
from .source import canonical, controls, digest, run, snapshots

ROTATION = "BCDA"


def rotated_prompt(case, old: dict) -> str:
    """Exploratory position check. Present the same facts one position earlier, keeping the example."""
    shifted = replace(case, probes=case.probes[1:] + case.probes[:1])
    return writer(shifted, {k: old[v] for k, v in zip(KEYS, ROTATION, strict=True)})


def rotate(root: Path, directory: Path) -> None:
    for i, case in enumerate(CASES):
        snapshot = snapshots(root, case)[case.old]
        n = len(CASES) + len(order(len(CASES))) + i
        _packet(directory, n, rotated_prompt(case, run(case, snapshot, "probes")), {})
        print(f"{n:02} {MODELS[i % 2]}")


def protocol_digest() -> str:
    files = ("cases", "channel", "checks", "grade", "protocol", "sessions", "source")
    return digest(canonical({p.name: digest(p.read_text(encoding="utf-8"))
                             for p in (Path(__file__).with_name(s + ".py") for s in files)}))


def collect(root: Path, directory: Path) -> dict:
    """Capture prompts by digest and responses verbatim. Store no paths or host identifiers."""
    tasks = order(len(CASES))
    records = {}
    for i, case in enumerate(CASES):
        trees = snapshots(root, case)
        data = controls(case, trees)
        decision = response(directory, i, writer(case, data["old"]), {})
        frozen = asset(case, trees, data["old"], decision)
        reads = {}
        for n, (index, model, condition) in enumerate(tasks, len(CASES)):
            if i != index:
                continue
            notes = memory(case, data["old"], frozen["keys"], condition, frozen["checks"])
            prompt = reader(case, trees[case.base][case.path], notes)
            result = response(directory, n, prompt, replies(data["current"]))
            reads[f"{n:02}"] = dict(model=model, condition=condition, **result)
        records[case.repo] = {
            "writer": dict(model=MODELS[i % 2], **decision), "asset": frozen,
            "probe_sha256": digest(canonical(data["current"])), "reads": reads,
        }
        if (directory / f"{len(CASES) + len(tasks):02}").exists():
            other = response(directory, len(CASES) + len(tasks) + i, rotated_prompt(case, data["old"]), {})
            records[case.repo]["rotation"] = dict(model=MODELS[i % 2], **other)
    return {"protocol_sha256": protocol_digest(), "effort": "medium", "cases": records}
