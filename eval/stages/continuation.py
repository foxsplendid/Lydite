"""Exploratory continuation from real first-round edits, without an upstream reset."""

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import shutil

from eval.repairs.grade import reference
from eval.repairs.protocol import MODELS, span
from eval.repairs.source import canonical, digest
from .cases import STORIES, Story
from .memory import handoff
from .protocol import apply, menu, parse, prompt
from .replay import reviewed
from .sessions import Session, protocol_digest, respond, sessions
from .source import controls, run, snapshots

POLICIES = ("cold", "saved", "calls", "refresh")


@dataclass(frozen=True)
class Continuation(Session):
    story: Story
    files: dict
    before: dict
    expected: dict


def schedule():
    jobs = [(i, m, p) for i in range(len(STORIES)) for m in MODELS for p in POLICIES]
    jobs.sort(key=lambda job: digest("continue-01:" + canonical(job)))
    return {f"{n:02}": job for n, job in enumerate(jobs)}


def fingerprint():
    return digest(protocol_digest() + Path(__file__).read_text(encoding="utf-8"))


def branch(index, trees, primary):
    story = STORIES[index]
    writer = MODELS[(index + 1) % 2]
    past = []
    for session in sessions(index, trees, records=primary):
        row = session.row
        if not row["stage"]:
            past.append(row)
        elif row["stage"] == 1 and row["model"] == writer and row["policy"] == "calls":
            past.append(row)
            break
    scout, patch = past
    current = apply(story, trees[story.bases[0]], patch["ask"], patch["edits"])
    revision = digest(canonical(current))
    issue = (
        "Take over a local working copy after a previous repair. The identifier above is a content digest. "
        "Both reports below might be stale. Resolve all remaining issues and preserve working behavior. "
        "If the code already meets both requirements, leave it unchanged and submit an empty edits list. "
        "Do not make unnecessary edits.\n"
        + "\n".join(story.issues)
    )
    if story.name == "sqlparse":
        issue += "\nThis includes ordinary BEGIN ... END compound blocks outside procedures."
    view = replace(story, bases=(story.bases[0], revision), issues=(story.issues[0], issue))
    return view, {**trees, revision: current}, [scout, patch]


def calibrate(story, trees, expected):
    """Check attainability on the actual edited tree. No reference is part of a packet."""
    files = trees[story.bases[1]].copy()
    before = run(story, files, "2")
    targets = {"packaging": "E", "tinydb": "", "sqlparse": "GHI", "marshmallow": "N"}
    for key in targets[story.name]:
        path, name = story.index[key]
        fixed = trees[story.fixes[1]][path]
        if story.name == "marshmallow":
            start, _, _ = span(fixed, name)
            lines = fixed.splitlines()
            lines.insert(start - 1, "        from itertools import zip_longest")
            fixed = "\n".join(lines) + "\n"
        files[path] = reference(files[path], fixed, name)
    if run(story, files, "2") != expected or (before == expected) != (story.name == "tinydb"):
        raise ValueError("Unexpected continuation control")
    return before


def context(story, trees, probes, menus, past, policy):
    check = "calls" if policy == "refresh" else policy
    notes, decisions = handoff(story, trees, probes, menus, past, check)
    fresh = []
    if policy == "refresh":
        # The host remeasures only blocked behavior keys for display. No old draft is promoted or rebound.
        lines = notes.splitlines()
        for i, (ref, action) in enumerate(decisions.items()):
            key = ref[1]
            if key.isdigit() and action == "anchor_changed":
                fresh.append(key)
                lines[i] = "Rerun on this working copy: " + menus[-1][key]
        notes = "\n".join(lines)
    return notes, decisions, fresh


def tasks(root, directory=None, prepare=False, records=None):
    primary = reviewed()
    for i, original in enumerate(STORIES):
        source = snapshots(root, original)
        expected = controls(original, source)[1]
        story, trees, past = branch(i, source, primary)
        before = calibrate(story, trees, expected)
        revisions = (story.prefix, *story.bases)
        probes = [run(story, trees[r], "probes") for r in revisions]
        menus = [menu(story, trees[r], p) for r, p in zip(revisions, probes, strict=True)]
        for number, (index, model, policy) in schedule().items():
            if i != index:
                continue
            notes, decisions, fresh = context(story, trees, probes, menus, past, policy)
            text = prompt(story, 2, notes).replace("Use [] to abstain.", "Use [] if both reports are resolved.")
            text = text.replace("Optional history from earlier revisions. It may be stale.",
                                "Optional observations. Only explicitly rerun results are current.")
            packet = {"prompt": text, "menu": menus[2]}
            if prepare:
                folder = directory / number
                folder.mkdir()
                (folder / "input.json").write_text(canonical(packet), encoding="utf-8")
                continue
            raw = respond(directory / number, packet) if records is None else records[number]
            _, edits = parse(2, raw["ask"], raw["answer"], menus[2])
            claim = {
                "repo": story.repo, "parents": [row["id"] for row in past], "snapshot": story.bases[1],
                "model": model, "policy": policy, "packet_sha256": digest(canonical(packet)),
                "decisions": decisions, "fresh": fresh, "ask": raw["ask"], "answer": raw["answer"],
            }
            if records is not None and claim != raw:
                raise ValueError(f"Changed continuation {number}")
            row = {**claim, "id": number, "stage": 2, "edits": edits}
            yield Continuation(claim, row, packet, notes, past, tuple(menus), tuple(probes),
                               story, trees[story.bases[1]], before, expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "collect", "replay"))
    parser.add_argument("repos", type=Path)
    parser.add_argument("--sessions", type=Path)
    args = parser.parse_args()
    if args.stage == "replay":
        from .longitudinal import replay

        print(json.dumps(replay(args.repos), indent=2, sort_keys=True))
        return
    directory = args.sessions
    if directory is None:
        parser.error("Pass --sessions for new tasks")
    channel = Path(__file__).with_name("channel.py")
    if args.stage == "prepare":
        directory.mkdir(mode=0o700)
        shutil.copyfile(channel, directory / "channel.py")
        (directory / "protocol.sha256").write_text(fingerprint(), encoding="ascii")
        list(tasks(args.repos, directory, prepare=True))
        for number, (_, model, _) in schedule().items():
            print(number, model)
    else:
        if ((directory / "protocol.sha256").read_text(encoding="ascii") != fingerprint()
                or (directory / "channel.py").read_bytes() != channel.read_bytes()):
            raise ValueError("Continuation protocol changed")
        records = {t.row["id"]: t.claim for t in tasks(args.repos, directory)}
        data = {"protocol_sha256": fingerprint(), "effort": "medium", "sessions": records}
        print(json.dumps(data, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
