"""Read pinned source objects offline and run the reviewed cases in disposable trees."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

from eval.repairs.grade import reference
from eval.repairs.protocol import span
from eval.repairs.source import _git, canonical, write_tree
from .cases import STORIES, Story


def tree(root: Path, story: Story, revision: str) -> dict[str, str]:
    repo = root / (story.name + ".git")
    paths = _git(repo, "ls-tree", "-r", "--name-only", revision, "--", story.package).decode().splitlines()
    files = {}
    for path in paths:
        if not path.endswith(".py") or "tests" in Path(path).parts:
            continue
        if not path.startswith(story.package + "/") or ".." in Path(path).parts:
            raise ValueError("Unexpected package path")
        files[path] = _git(repo, "cat-file", "blob", revision + ":" + path).decode()
    if story.name == "marshmallow":
        files.update(tree(root, STORIES[0], STORIES[0].prefix))
    return files


def snapshots(root: Path, story: Story) -> dict[str, dict[str, str]]:
    repo = root / (story.name + ".git")
    prior = story.prefix
    for base, fix in zip(story.bases, story.fixes, strict=True):
        _git(repo, "merge-base", "--is-ancestor", prior, base)
        if _git(repo, "rev-parse", fix + "^").decode().strip() != base:
            raise ValueError("Unexpected parent")
        changes = _git(repo, "diff", "--name-only", base, fix).decode().splitlines()
        if not (any(path in changes for path, _ in story.index.values())
                and any("test" in path and path.endswith(".py") for path in changes)):
            raise ValueError("Missing source or upstream test")
        prior = fix
    return {rev: tree(root, story, rev) for rev in (story.prefix, *story.bases, *story.fixes)}


def run(story: Story, files: dict, mode: str, seed: int = 0) -> dict:
    """Only for pinned code or reviewed edits. Interpreter isolation is not a security sandbox."""
    with tempfile.TemporaryDirectory(prefix="stages-") as temp:
        write_tree(Path(temp), files)
        worker = Path(__file__).with_name("worker.py").resolve()
        process = subprocess.run(
            [sys.executable, "-PsBS", str(worker), story.name, mode, canonical(story.index)],
            cwd=temp, timeout=8, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env={"HOME": temp, "TMPDIR": temp, "TZ": "UTC", "PYTHONHASHSEED": str(seed)},
        )
        if process.returncode:
            raise RuntimeError(f"{story.name} {mode} failed\n{process.stderr[-800:]}")
        return json.loads(process.stdout)


def body_reference(story, stage, base, fixed):
    """Apply only edited catalog bodies, moving two new module imports inside their users."""
    result = base.copy()
    for path, name in story.index.values():
        lo, hi, _ = span(base[path], name)
        start, end, _ = span(fixed[path], name)
        lines = fixed[path].splitlines()
        if base[path].splitlines()[lo - 1:hi] == lines[start - 1:end]:
            continue
        if story.name == "marshmallow":
            imports = ("from marshmallow.exceptions import SCHEMA", "from itertools import zip_longest")
            lines.insert(start - 1, "        " + imports[stage - 1])
        result[path] = reference(result[path], "\n".join(lines) + "\n", name)
    return result


def controls(story, trees):
    results = []
    for stage, (base, fix) in enumerate(zip(story.bases, story.fixes, strict=True), 1):
        before = run(story, trees[base], str(stage))
        after = run(story, trees[fix], str(stage))
        limited = body_reference(story, stage, trees[base], trees[fix])
        if not (before["repair"] and before["preserve"] and not any(before["repair"].values())
                and all(before["preserve"].values()) and after == run(story, limited, str(stage))
                and all(after[k] == dict.fromkeys(before[k], True) for k in ("repair", "preserve"))):
            raise ValueError(f"Calibration failed for {story.name} stage {stage}: {before} -> {after}")
        results.append(after)
    return results
