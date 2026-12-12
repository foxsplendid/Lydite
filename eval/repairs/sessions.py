"""Prepare a fresh set of blinded local tasks. An operator assigns each task to a new session."""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import shutil

from .cases import CASES
from .protocol import MODELS, order, reader, memory, recheck, replies, selection, writer
from .source import canonical, controls, digest, snapshots


def _packet(directory: Path, n: int, prompt: str, probes: dict) -> None:
    folder = directory / f"{n:02}"
    folder.mkdir()
    (folder / "input.json").write_text(canonical({"prompt": prompt, "probes": probes}), encoding="utf-8")


def writers(root: Path, directory: Path) -> None:
    directory.mkdir(mode=0o700)
    shutil.copyfile(Path(__file__).with_name("channel.py"), directory / "channel.py")
    for i, case in enumerate(CASES):
        data = controls(case, snapshots(root, case))
        _packet(directory, i, writer(case, data["old"]), {})
        print(f"{i:02} {MODELS[i % 2]}")


def response(directory: Path, n: int, prompt: str, probes: dict) -> dict:
    folder = directory / f"{n:02}"
    packet = (folder / "input.json").read_text(encoding="utf-8")
    if packet != canonical({"prompt": prompt, "probes": probes}):
        raise ValueError(f"Packet mismatch at session {n}")
    request = folder / "request.txt"
    query = request.read_text(encoding="ascii") if request.exists() else ""
    if len(query) > 2 or len(set(query)) != len(query) or not set(query) <= probes.keys():
        raise ValueError("Invalid probe request")
    answer = (folder / "answer.txt").read_text(encoding="utf-8")
    return {"prompt_sha256": digest(prompt), "ask": query, "answer": answer}


def asset(case, trees: dict, old: dict, decision: dict) -> dict:
    keys = selection(decision["answer"])
    checks = {name: recheck(case, trees, old, keys, kind)
              for name, kind in (("file", "file_blob"), ("symbol", "symbol_ast"))}
    return {"asset_sha256": digest(canonical([asdict(case), old, decision])), "keys": keys, "checks": checks}


def readers(root: Path, directory: Path, indices=range(len(CASES))) -> None:
    tasks = order(len(CASES))
    for i in indices:
        case = CASES[i]
        trees = snapshots(root, case)
        data = controls(case, trees)
        decision = response(directory, i, writer(case, data["old"]), {})
        frozen = asset(case, trees, data["old"], decision)
        for n, (index, model, condition) in enumerate(tasks, len(CASES)):
            if index == i:
                notes = memory(case, data["old"], frozen["keys"], condition, frozen["checks"])
                prompt = reader(case, trees[case.base][case.path], notes)
                _packet(directory, n, prompt, replies(data["current"]))
    for n, (index, model, _) in enumerate(tasks, len(CASES)):
        if index in indices:
            print(f"{n:02} {model}")
