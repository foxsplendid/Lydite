"""Fixed schedules, bounded exploration and non-executing patch validation."""

import json

from eval.repairs.grade import patch
from eval.repairs.protocol import MEMORY_BUDGET, MODELS, span
from eval.repairs.source import canonical, digest
from lydite.folding import estimate_tokens

from .cases import STORIES
from .channel import validate

CONDITIONS = ("cold", "history", "saved", "entry", "calls")
LIMIT = 3600
CAPACITY = 4


def schedule():
    jobs = [(i, 0, MODELS[i % 2], "scout") for i in range(len(STORIES))]
    for stage in (1, 2):
        policies = CONDITIONS if stage == 1 else (*CONDITIONS, "rolling")
        group = [(i, stage, m, p) for i in range(len(STORIES)) for m in MODELS for p in policies]
        jobs.extend(sorted(group, key=lambda job: digest("stages-01:" + canonical(job))))
    return {f"{n:02}": job for n, job in enumerate(jobs)}


def label(story, key):
    path, name = story.index[key]
    return f"{key}. {path.removeprefix(story.package + '/')} {name}"


def menu(story, files, probes):
    items = {}
    for key, (path, name) in story.index.items():
        first, end, header = span(files[path], name)
        lines = files[path].splitlines()[first - 1:end]
        items[key] = "\n".join([label(story, key), header, *(f"{i:02d}|{line}" for i, line in enumerate(lines, 1))])
    for i, text in enumerate(story.probes, 1):
        result = probes[str(i)]
        items[str(i)] = f"{i}. {text} => {canonical(result['outcome'])} (observed {result['visited']})"
    return items


def prompt(story, stage, notes):
    revision = (story.prefix, *story.bases)[stage]
    lines = [
        f"{story.repo} at {revision[:12]} (Python 3.12).",
        story.issues[stage - 1] if stage else f"Explore this subsystem for future maintenance. {story.topic}",
        "Available function bodies (docstrings omitted) and behavior probes (observed letters are first visits",
        "to listed functions in order, not a complete call graph). Choose what to inspect.",
        *(label(story, k) for k in story.index),
        *(f"{n}. {text}" for n, text in enumerate(story.probes, 1)),
    ]
    if stage:
        lines.extend(["Optional history from earlier revisions. It may be stale. Old line numbers are not editable.",
                      notes])
    lines.extend([
        "Append ask and 1-3 menu keys without spaces to the same command. Use up to 3 batches,",
        "at most 6 different keys total. Never repeat a key. Only use this channel.",
        "Submit one JSON object with these fields.",
    ])
    if stage:
        lines.extend([
            r'"edits": list of [letter,first,last,"replacement"] arrays. Use [] to abstain.',
            "Fix the issue with minimal code. Edit up to 3 functions you requested in this session.",
            "Use inclusive, disjoint numbered body lines. Keep full indentation after | but omit line prefixes.",
            r'Use \n between replacement lines and "" to delete. Local stdlib or package imports allowed.',
        ])
    if stage < 2:
        lines.extend([
            '"keep": list of up to 3 strings for future work in priority order. Use different keys requested',
            'in this session only. Keep a measured result as a digit or one nonblank body line as "letter:number".',
            'These exact pre-edit observations will be handed on. Use [] for none.',
            '"why": brief English explanation of the selection for the experiment log only.',
        ])
    lines.extend([
        f"Limit {LIMIT} UTF-8 bytes total, 1800 per function including JSON.",
        "Append submit to the same command with JSON on stdin via a single-quoted shell heredoc.",
        "Do not run patches or other commands.",
    ])
    if estimate_tokens(notes) > MEMORY_BUDGET:
        raise ValueError("Over budget history")
    return "\n".join(lines)


def selection(data, asked, items):
    keep = data["keep"]
    if (not isinstance(keep, list) or len(keep) > 3 or not isinstance(data["why"], str)
            or not data["why"].strip()):
        raise ValueError("Invalid checkpoint")
    result = {}
    for ref in keep:
        if not isinstance(ref, str):
            raise ValueError("Invalid key")
        key, _, line = ref.partition(":")
        if len(key) != 1 or key not in asked or key in result:
            raise ValueError("Expected distinct requested keys")
        if key.isdigit() and key == ref:
            result[key] = items[key]
        elif key.isalpha() and line.isascii() and line.isdigit() and 1 <= int(line) <= 999:
            prefix = f"{int(line):02d}|"
            value, = [s[len(prefix):].strip() for s in items[key].splitlines() if s.startswith(prefix)]
            if not value:
                raise ValueError("Blank line")
            result[key] = items[key].splitlines()[0] + " | " + value
        else:
            raise ValueError("Expected a digit or letter:line")
    return result


def parse(stage, batches, answer, items):
    validate(batches, items)
    if len(answer.encode()) > LIMIT:
        raise ValueError("Response over budget")
    data = json.loads(answer)
    fields = ({"edits"} if stage else set()) | ({"keep", "why"} if stage < 2 else set())
    if not isinstance(data, dict) or set(data) != fields:
        raise ValueError("Incorrect response fields")
    kept = selection(data, "".join(batches), items) if stage < 2 else {}
    return kept, data.get("edits")


def apply(story, files, batches, edits):
    if not isinstance(edits, list):
        raise ValueError("Expected a list of edits")
    grouped = {}
    for edit in edits:
        if (not isinstance(edit, list) or len(edit) != 4 or not isinstance(edit[0], str)
                or edit[0] not in story.index or edit[0] not in "".join(batches)):
            raise ValueError("Edit requires a requested body")
        grouped.setdefault(edit[0], []).append(edit[1:])
    if len(grouped) > 3:
        raise ValueError("Too many targets")
    result = files.copy()
    for key, changes in grouped.items():
        path, name = story.index[key]
        result[path] = patch(result[path], name, canonical({"edits": changes}))
    return result
