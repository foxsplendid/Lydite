"""Create blind packets or regenerate them from earlier contact with the channel."""

from dataclasses import dataclass
from pathlib import Path
import shutil

from eval.repairs.protocol import MODELS
from eval.repairs.source import canonical, digest
from .cases import STORIES
from .channel import requests
from .memory import handoff
from .protocol import menu, parse, prompt, schedule
from .source import controls, run, snapshots


@dataclass(frozen=True)
class Session:
    claim: dict
    row: dict
    packet: dict
    notes: str
    past: list
    menus: tuple
    probes: tuple


def protocol_digest():
    directory = Path(__file__).parent
    paths = [directory / (name + ".py") for name in
             ("cases", "channel", "memory", "protocol", "sessions", "source", "worker")]
    paths.extend(directory.parent / "repairs" / (name + ".py") for name in ("grade", "protocol", "source"))
    return digest(canonical({p.relative_to(directory.parent).as_posix(): digest(p.read_text(encoding="utf-8"))
                             for p in paths}))


def respond(folder, packet):
    if (folder / "input.json").read_text(encoding="utf-8") != canonical(packet):
        raise ValueError(f"Packet mismatch at {folder.name}")
    return {"ask": requests(folder), "answer": (folder / "answer.txt").read_text(encoding="utf-8")}


def parents(index, stage, model, policy, rows):
    if not stage:
        return []
    prefix = [rows[(0, MODELS[index % 2], "scout")]]
    if stage == 1:
        return prefix
    # Both readers get the same second checkpoint, except in the longitudinal condition.
    writer = (1, model, "calls") if policy == "rolling" else (1, MODELS[(index + 1) % 2], "cold")
    return [*prefix, rows[writer]]


def sessions(index, trees, *, directory=None, prepare=None, records=None):
    """Regenerate all inputs in time order. Only the scorer may run a reviewed response."""
    story = STORIES[index]
    revisions = (story.prefix, *story.bases)
    probes, menus, rows = [], [], {}
    for number, (i, stage, model, policy) in schedule().items():
        if i != index or (prepare is not None and stage > prepare):
            continue
        if len(menus) == stage:
            files = trees[revisions[stage]]
            probes.append(run(story, files, "probes"))
            menus.append(menu(story, files, probes[-1]))
        past = parents(index, stage, model, policy, rows)
        notes, decisions = handoff(story, trees, probes, menus, past, policy)
        packet = {"prompt": prompt(story, stage, notes), "menu": menus[stage]}
        if stage == prepare:
            folder = directory / number
            folder.mkdir()
            (folder / "input.json").write_text(canonical(packet), encoding="utf-8")
            continue
        raw = respond(directory / number, packet) if records is None else records[number]
        kept, edits = parse(stage, raw["ask"], raw["answer"], packet["menu"])
        claim = {
            "repo": story.repo, "stage": stage, "model": model, "policy": policy,
            "packet_sha256": digest(canonical(packet)), "decisions": decisions,
            "ask": raw["ask"], "answer": raw["answer"],
        }
        if records is not None and claim != raw:
            raise ValueError(f"Invalid record {number}")
        row = {**claim, "id": number, "kept": kept, "edits": edits}
        rows[stage, model, policy] = row
        # Retain precisely the snapshots visible now, even when scoring is deferred.
        yield Session(claim, row, packet, notes, past, tuple(menus), tuple(probes))


def collect(root, directory, prepare=None):
    if prepare == 0:
        directory.mkdir(mode=0o700)
        shutil.copyfile(Path(__file__).with_name("channel.py"), directory / "channel.py")
        (directory / "protocol.sha256").write_text(protocol_digest(), encoding="ascii")
    if ((directory / "protocol.sha256").read_text(encoding="ascii") != protocol_digest()
            or (directory / "channel.py").read_bytes() != Path(__file__).with_name("channel.py").read_bytes()):
        raise ValueError("Protocol changed")
    records = {}
    for i, story in enumerate(STORIES):
        trees = snapshots(root, story)
        controls(story, trees)
        for session in sessions(i, trees, directory=directory, prepare=prepare):
            records[session.row["id"]] = session.claim
    if prepare is not None:
        for number, (_, stage, model, _) in schedule().items():
            if stage == prepare:
                print(number, model)
    else:
        return {"protocol_sha256": protocol_digest(), "effort": "medium", "sessions": records}
