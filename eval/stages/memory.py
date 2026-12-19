"""Replay two handoffs via temporary MCP stores. No current outcome informs a handoff."""

from pathlib import Path
import tempfile

from eval.history_transfer import call
from eval.repairs.protocol import MEMORY_BUDGET
from eval.repairs.source import write_tree
from lydite import store
from lydite.folding import estimate_tokens

from .protocol import CAPACITY


def slots(choices):
    """Newest checkpoint first, writer order within each. Freeze positions before verification."""
    result = {}
    for stage in reversed(range(len(choices))):
        for key in choices[stage]:
            result.setdefault(key, str(stage) + key)
    return list(result.values())[:CAPACITY]


def fact(story, stage, key, text, observed, policy):
    path_keys = observed[key]["visited"] if key.isdigit() else key
    if policy == "entry":
        path_keys = path_keys[:1]
    anchors = []
    for symbol in path_keys:
        path, selector = story.index[symbol]
        anchors.append({"rel_path": path, "anchor_kind": "symbol_ast", "selector": selector.split(".")})
    revision = (story.prefix, *story.bases)[stage]
    return {"kind": "fact", "name": "item-" + key.lower(), "origin": "tool_verified",
            "text": revision[:12] + " " + text, "anchors": anchors}


def verify(story, trees, probes, choices, policy):
    """Never rebind old drafts. An invalidated observation cannot reappear on a later transition."""
    revisions = (story.prefix, *story.bases)
    ids, facts, status = {}, {}, {}
    with tempfile.TemporaryDirectory(prefix="stage-memory-") as folder:
        home, repo = Path(folder) / "db", Path(folder) / "repo"

        def advance(revision):
            write_tree(repo, {p: trees[revision][p] for p, _ in story.index.values()})

        advance(revisions[0])
        store.init_store(home)
        store.register_project(home, "stages", repo)
        for stage, kept in enumerate(choices):
            current = {str(stage) + k: fact(story, stage, k, text, probes[stage], policy)
                       for k, text in kept.items()}
            if current:
                fold = call(home, "fold_context", {
                    "project": "stages", "task_id": "repair", "session": f"writer-{stage}",
                    "fold_key": f"checkpoint-{stage}", "boundary_kind": "budget_watermark",
                    "summary": story.topic, "candidate_entries": list(current.values()),
                })["structuredContent"]
                for ref, row in zip(current, fold["proposed_entries"], strict=True):
                    ids[ref] = row["id"]
                facts.update(current)
            advance(revisions[stage + 1])
            live = [r for r in slots(choices[:stage + 1]) if status.get(r, "retained") == "retained"]
            plan = call(home, "plan_fold", {
                "project": "stages", "retained_ids": [ids[r] for r in live],
                "candidate_entries": [], "capacity": CAPACITY,
            })["structuredContent"]
            for ref, row in zip(live, plan["prior"], strict=True):
                if ids[ref] != row["id"] or row["reason"] not in ("retained", "anchor_changed"):
                    raise ValueError("Unexpected evidence decision")
                status[ref] = row["reason"]
                if (ids[ref] in plan["retained_ids"]) != (status[ref] == "retained"):
                    raise ValueError("Inconsistent retention")
                if status[ref] == "retained":
                    entry = call(home, "get_entry", {"id": ids[ref]})["structuredContent"]["entry"]
                    if entry["text"] != facts[ref]["text"] or entry["state"] != "draft":
                        raise ValueError("Unexpected recovered draft")
    return {r: status[r] for r in slots(choices)}


def history(story, past, menus):
    """Pack the newest whole replies that fit. An older copy never replaces a newer one."""
    lines, included, seen = [], [], set()
    for stage in reversed(range(len(past))):
        rev = (story.prefix, *story.bases)[stage]
        for key in reversed("".join(past[stage]["ask"])):
            if key in seen:
                continue
            seen.add(key)
            item = rev[:12] + " " + menus[stage][key]
            if estimate_tokens("\n".join([*lines, item])) <= MEMORY_BUDGET:
                included.append(str(stage) + key)
                lines.append(item)
    return "\n".join(lines), dict.fromkeys(included, "shown")


def handoff(story, trees, probes, menus, past, policy):
    if policy in ("scout", "cold"):
        return "", {}
    if policy == "history":
        return history(story, past, menus)
    choices = [row["kept"] for row in past]
    if policy == "saved":
        decisions = dict.fromkeys(slots(choices), "shown")
    else:
        decisions = verify(story, trees, probes, choices, "calls" if policy == "rolling" else policy)
    lines = []
    for ref, action in decisions.items():
        stage, key = int(ref[0]), ref[1]
        if action == "anchor_changed":
            lines.append(f"{key}. Source evidence changed. Recheck if relevant.")
        else:
            rev = (story.prefix, *story.bases)[stage]
            lines.append(rev[:12] + " " + choices[stage][key])
    return "\n".join(lines), decisions
