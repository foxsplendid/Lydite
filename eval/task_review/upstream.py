"""Post-trial checks using pinned upstream tests that were absent from the scoring packets."""

from __future__ import annotations

import argparse
import ast
from contextlib import ExitStack, redirect_stdout
from datetime import time
from io import StringIO
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


def tag_checks():
    """Run selected public pytest functions using their literal parameters and a setattr stand-in."""
    from packaging import tags

    targets = {"test_platform_tags", "test_no_abi3_in_threaded_interpreter",
               "test_no_abi3t_in_non_threaded_interpreter"}
    tests = ast.parse(Path("tags_tests.py").read_text(encoding="utf-8"))
    results = {}
    for node in ast.walk(tests):
        if not isinstance(node, ast.FunctionDef) or node.name not in targets:
            continue
        params = ast.literal_eval(node.decorator_list[0].args[1]) if node.decorator_list else [None]
        node.decorator_list = []
        module = ast.Module(body=[node], type_ignores=[])
        env = {"tags": tags, "platform": platform}
        exec(compile(module, "tags_tests.py", "exec"), env)
        for n, param in enumerate(params):
            with ExitStack() as stack:
                class MonkeyPatch:
                    def setattr(self, obj, name, replacement):
                        stack.enter_context(patch.object(obj, name, replacement))
                if node.name == "test_platform_tags":
                    args = [*param, MonkeyPatch()]
                else:
                    args = [None, param] if param else [None]
                try:
                    env[node.name](*args)
                    passed = True
                except AssertionError:
                    passed = False
                results[f"{node.name}.{n}"] = passed
    if len(results) != 10:
        raise ValueError("Missing platform tests")
    return results


def check(key):
    if key == "tags":
        return tag_checks()
    if key == "toml":
        from toml.decoder import TomlDecodeError, loads

        try:
            meeting = loads(Path("time_cases.toml").read_text(encoding="utf-8"))["meeting"]
            passed = meeting["inspace"]["time"] == meeting["nospace"]["time"] == time(10)
        except (TomlDecodeError, KeyError):
            passed = False
        return {"upstream_time_document": passed}
    if key == "roman":
        names = ["roman_base_tests.TestRoman",
                 "roman_tests.TestRoman.test_fromRoman_ignores_surrounding_whitespace"]
    elif key == "json":
        names = ["test_decode.TestDecode", "test_fail.TestFail"]
    else:
        raise ValueError(key)
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(names)
    if loader.errors:
        raise ValueError(loader.errors)
    result = unittest.TestResult()
    with redirect_stdout(StringIO()):
        suite.run(result)
    if result.skipped:
        raise ValueError(result.skipped)
    failed = {test.id().split(" ")[0] for test, _ in result.failures + result.errors}
    report = {"count": result.testsRun, "failed": sorted(failed)}
    if key == "json":
        # Use assertion messages only. Exclude tracebacks and temporary paths.
        report["diagnostics"] = {test.id(): detail.splitlines()[-1] for test, detail in result.failures}
    return report


def supplemental(directory):
    from .fixtures import HERE, digest
    files = {}
    for spec in json.loads((HERE / "upstream.json").read_text(encoding="utf-8")):
        name = spec["name"]
        data = (directory / name).read_bytes().decode("utf-8")
        if digest(data) != spec["sha256"]:
            raise ValueError(f"Upstream test mismatch: {name}")
        files[name] = data
    return files


def execute(files, key, source):
    from .fixtures import HERE, MODULES
    with tempfile.TemporaryDirectory(prefix="lydite-upstream-") as folder:
        root = Path(folder)
        target = root.joinpath(*MODULES[key].split(".")).with_suffix(".py")
        if target.parent != root:
            target.parent.mkdir()
            init = files["json_init.py"] if key == "json" else ""
            (target.parent / "__init__.py").write_bytes(init.encode())
            for name, data in files.items():
                if name.startswith(key + "-") and name.count("-") == 1:
                    (target.parent / name.split("-")[1]).write_bytes(data.encode())
        target.write_bytes(source.encode())
        if key == "json":
            for name in ("encoder.py", "raw_json.py"):
                (target.parent / name).write_bytes(files[name].encode())
        for name in {"roman": ["roman_base_tests.py", "roman_tests.py"], "json": ["test_fail.py", "test_decode.py"],
                     "tags": ["tags_tests.py"], "toml": ["time_cases.toml"]}[key]:
            (root / name).write_bytes(files[name].encode())
        result = subprocess.check_output(
            [sys.executable, "-IBS", str(HERE / "upstream.py"), key], cwd=root, encoding="utf-8", timeout=15,
            env={"HOME": folder, "TMPDIR": folder, "TZ": "UTC"})
        return json.loads(result)


def finished(files, trial):
    from .protocol import MODES, schedule
    from .replay import start, validate
    states = {}
    for i, (key, stage, mode, _) in enumerate(schedule()):
        before = start(files, key) if stage == 1 else states[key, mode]
        answer = trial["responses"][f"j{i:02d}"]["answer"]
        after, _ = validate(key, stage, before, answer)
        for branch in MODES if stage == 1 else [mode]:
            states[key, branch] = after
    return states


def evaluate(files, trial):
    from .fixtures import MODULES
    from .protocol import MODES
    final = finished(files, trial)
    results = {}
    for key in MODULES:
        results[key] = {}
        for label in ("1-base", "2-fix", *MODES):
            source = final[key, label]["source"] if label in MODES else files[f"{key}-{label}.py"]
            results[key][label] = execute(files, key, source)
    return results


def main():
    from .__main__ import record
    from .fixtures import load
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    directory = parser.parse_args().fixtures
    files = {**load(directory), **supplemental(directory)}
    results = evaluate(files, record())
    for key, variants in results.items():
        for label, data in variants.items():
            if "failed" in data:
                print(key, label, data["count"], "failures", data["failed"])
            else:
                print(key, label, len(data), "failures", [k for k, ok in data.items() if not ok])


if __name__ == "__main__":
    if __package__:
        main()
    else:
        sys.path.insert(0, str(Path.cwd()))
        print(json.dumps(check(sys.argv[1])))
