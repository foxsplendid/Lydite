"""Read pinned public Git objects. No checkout, setup hooks, network or package installs."""

from __future__ import annotations

import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .cases import Case


def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", f"--git-dir={repo}", *args], timeout=20,
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
             "GIT_NO_LAZY_FETCH": "1",
             "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ""},
    )


def snapshots(root: Path, case: Case) -> dict[str, dict[str, str]]:
    repo = root / (case.repo.split("/")[1] + ".git")
    if _git(repo, "rev-parse", case.fix + "^").decode().strip() != case.base:
        raise ValueError("Unexpected fix parent")
    _git(repo, "merge-base", "--is-ancestor", case.old, case.base)
    changes = _git(repo, "diff-tree", "-r", "--no-commit-id", "--name-only", case.base, case.fix).decode()
    if not {case.path, case.upstream_test} <= set(changes.splitlines()):
        raise ValueError("Expected source and regression test changes")
    nearby = {
        "more-itertools": ["recipes.py"], "cachetools": ["keys.py"],
        "python-semver": ["_types.py"], "toolz": ["compatibility.py"],
    }
    directory = Path(case.path).parent
    name = case.repo.split("/")[1]
    result = {}
    for revision in (case.old, case.base, case.fix):
        paths = [case.path] + [str(directory / p) for p in nearby.get(name, [])]
        if name == "click":
            names = _git(repo, "ls-tree", "--name-only", revision + ":" + str(directory)).decode()
            paths = [str(directory / p) for p in names.splitlines() if p.endswith(".py") and Path(p).name == p]
        result[revision] = {p: _git(repo, "cat-file", "blob", f"{revision}:{p}").decode() for p in paths}
    return result


def write_tree(directory: Path, files: dict[str, str]) -> None:
    for path, content in files.items():
        file = directory / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(content, encoding="utf-8")


def run(case: Case, files: dict[str, str], mode: str) -> dict:
    """Only for pinned sources and reviewed edits. An isolated interpreter is not a security sandbox."""
    with tempfile.TemporaryDirectory(prefix="repair-") as temp:
        write_tree(Path(temp), files)
        test = Path(__file__).with_name("checks.py").resolve()
        process = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(test), case.repo.split("/")[1], mode],
            cwd=temp, timeout=6, env={"HOME": temp, "TMPDIR": temp, "TZ": "UTC"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        if process.returncode:
            raise RuntimeError(f"{case.repo} {mode} failed\n{process.stderr[-800:]}")
        return json.loads(process.stdout)


def target(code: str, selector: str) -> ast.FunctionDef:
    node = ast.parse(code)
    for name in selector.split("."):
        node, = [n for n in node.body if getattr(n, "name", "") == name]
    if not isinstance(node, ast.FunctionDef):
        raise ValueError("Expected a function")
    return node


def controls(case: Case, trees: dict) -> dict:
    before = run(case, trees[case.base], "tests")
    after = run(case, trees[case.fix], "tests")
    if not (before.keys() == after.keys() == {"control", "fix"} and before["fix"] and before["control"]
            and all(before[k].keys() == after[k].keys() for k in before)
            and all(before["control"].values()) and not any(before["fix"].values())
            and all(all(values.values()) for values in after.values())):
        raise ValueError(f"Calibration failed for {case.repo}: {before} -> {after}")
    return {"old": run(case, trees[case.old], "probes"), "current": run(case, trees[case.base], "probes"),
            "before": before, "after": after}
