"""Recheck compact history boundaries and local read costs without upstream files."""

import gc
from pathlib import Path
from statistics import median
import tempfile
from time import perf_counter
import tracemalloc
from unittest.mock import patch

from lydite import fold_plan, review, store, transcripts
from .history import History


def measure(h, compact):
    def read():
        return fold_plan.resume_task(h.home, project=h.key, view="approved", topic="fact:contract", compact=compact)

    calls = 0
    connect = store._connect_ro

    def count(db):
        nonlocal calls
        if db == transcripts.transcripts_db_path(h.home):
            calls += 1
        return connect(db)

    with patch.object(store, "_connect_ro", count):
        data = read()
    if data["retained_ids"] != [h.heads["contract"]]:
        raise ValueError("Lost current evidence")
    if compact and (data["compacted_versions"] != h.steps - 1
                    or data["remaining_references"] != fold_plan.MAX_COMPACT_REFERENCES - h.steps):
        raise ValueError("Wrong capacity or compaction count")
    times = []
    for _ in range(3):
        start = perf_counter()
        if read() != data:
            raise ValueError("Nondeterministic recovery")
        times.append((perf_counter() - start) * 1000)
    gc.collect()
    tracemalloc.start()
    try:
        if read() != data:
            raise ValueError("Changed under instrumentation")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"references": h.steps, "compact": compact, "episode_db_opens": calls,
            "median_ms": round(median(times), 2), "peak_python_kib": round(peak / 1024, 1)}


def sweep(folder):
    h = History(folder, "parser", 0, None)
    limit = fold_plan.MAX_COMPACT_REFERENCES
    for n in range(1, limit + 1):
        h.save("contract", f"Use step {n}.", approve=False)
        if n in {1, fold_plan.MAX_INPUTS, fold_plan.MAX_INPUTS + 1, 160, limit}:
            h.approve("contract")
            if n == fold_plan.MAX_INPUTS:
                yield measure(h, False)
            yield measure(h, True)
    args = {"project": h.key, "view": "approved", "topic": "fact:contract"}
    if fold_plan.resume_task(h.home, **args)["withheld"] != {"history_limit": 1}:
        raise ValueError("Default mode exceeded the old bound")
    first, body = h.original
    first.write_bytes(b"Reconciliation required.\n")
    drift = fold_plan.resume_task(h.home, compact=True, **args)
    if drift["status"] != "needs_review" or not drift["withheld"].get("anchor_changed"):
        raise ValueError("Oldest drift did not block the head")
    first.write_bytes(body)
    if fold_plan.resume_task(h.home, compact=True, **args)["retained_ids"] != [h.heads["contract"]]:
        raise ValueError("Restored proof did not recover")
    h.save("other", "Too many proposals.", approve=False)
    if fold_plan.resume_task(h.home, compact=True, **args)["withheld"] != {"history_limit": 1}:
        raise ValueError("Topic bypassed the history bound")
    try:
        h.approve("other")
    except review.ReviewSafetyError as exc:
        if "history limit" not in str(exc):
            raise
    else:
        raise ValueError("Over-limit approval succeeded")
    yield {"oldest_drift_blocked": True, "restored": True, "overflow_blocked_at": h.steps}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="history-limit-") as folder:
        for result in sweep(Path(folder)):
            print(result, flush=True)
