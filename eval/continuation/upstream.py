"""Run selected, pinned public tests before scoring any memory condition.

Use a trusted checkout. Subprocesses isolate imports and limit runtime, not filesystem access.
"""

import ast
import hashlib
from importlib import import_module
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
TARGETS = {"parser": "parse_binding", "markup": "striptags", "style": "ambiguous_identifier",
           "groups": "partition_all"}


def load(folder):
    files = {}
    for item in json.loads((HERE / "fixtures.json").read_text(encoding="utf-8")):
        data = (folder / item["name"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError(f"Unverified fixture: {item['name']}")
        files[item["name"]] = data.decode("utf-8")
    return files


def test_body(tree, name, env):
    node, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    decorators, node.decorator_list = node.decorator_list, []
    exec(compile(ast.Module(body=[node], type_ignores=[]), "upstream_tests.py", "exec"), env)
    return env[name], decorators


def style_cases(test_text, upstream_function):
    # Read the maintainers' cases from the published docstring, never the candidate's.
    for line in upstream_function.splitlines():
        code, sep, example = line.strip().partition(": ")
        if sep and code in ("Okay", "E741", "E742", "E743"):
            yield example, [] if code == "Okay" else [code]
    # The companion walrus example must still be diagnosed.
    _, block = test_text.split("#: E741\n")
    yield block, ["E741"]


def run_tests(key):
    sys.path.insert(0, str(Path.cwd()))
    lib = import_module("subject")
    test_text = Path("upstream_tests.py").read_text(encoding="utf-8")
    results = {}

    def check(label, function, *args):
        try:
            function(*args)
            results[label] = True
        except Exception:
            results[label] = False

    if key == "style":
        docs = Path("examples.txt").read_text(encoding="utf-8")
        for i, (source, expected) in enumerate(style_cases(test_text, docs)):
            # Checker splits logical lines and excludes the tokenizer's ENDMARKER.
            checker = lib.Checker(lines=(source.rstrip("\n") + "\n").splitlines(True), select=["E74"])
            actual = []
            def collect(row, column, message, check):
                if check is lib.ambiguous_identifier:
                    actual.append(message[:4])
            checker.report_error = collect
            checker.check_all()
            results[f"identifier.{i}"] = sorted(actual) == expected
        return results

    tree = ast.parse(test_text)
    if key == "parser":
        env = {"io": io, "parse_stream": lib.parse_stream, "Binding": lib.Binding, "Original": lib.Original}
        fn, decorators = test_body(tree, "test_parse_stream", env)
        # The upstream decorator contains the actual Binding and Original constructors.
        cases = ast.Assign(targets=[ast.Name(id="cases", ctx=ast.Store())], value=decorators[0].args[1])
        params = ast.fix_missing_locations(ast.Module(body=[cases], type_ignores=[]))
        exec(compile(params, "upstream_tests.py", "exec"), env)
        for i, pair in enumerate(env["cases"]):
            check(f"parse_stream.{i}", fn, *pair)
    elif key == "markup":
        for name in ("test_escaping", "test_unescape", "test_type_behavior"):
            fn, _ = test_body(tree, name, {"Markup": lib.Markup})
            check(name, fn, *([lib.escape] if name == "test_escaping" else []))
    elif key == "groups":
        from toolz.utils import raises
        for name in ("test_partition", "test_partition_all"):
            fn, _ = test_body(tree, name, {"raises": raises, "partition": lib.partition,
                                          "partition_all": lib.partition_all})
            check(name, fn)
    return results


def run(files, key, source, *, author=None, integration=None, stage=1, choice=0):
    with tempfile.TemporaryDirectory(prefix="continuation-check-") as folder:
        root = Path(folder)
        package = root / "subject"
        package.mkdir()
        (package / "__init__.py").write_bytes(source.encode())
        (root / "upstream_tests.py").write_bytes(files[key + "-test.py"].encode())
        if key == "groups":
            (root / "toolz").mkdir()
            (root / "toolz" / "__init__.py").touch()
            (root / "toolz" / "utils.py").write_bytes(files["groups-utils.py"].encode())
        elif key == "markup":
            (package / "_native.py").write_bytes(files["markup-native.py"].encode())
        elif key == "style":
            tree = ast.parse(files["style-fix.py"])
            node, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == TARGETS[key]]
            (root / "examples.txt").write_bytes(ast.get_docstring(node).encode())
        cmd = [sys.executable, "-IBS", str(HERE / "upstream.py"), key]
        if author is not None or integration is not None:
            mode = "author" if author is not None else "integration"
            (root / (mode + ".py")).write_bytes((author if mode == "author" else integration).encode())
            cmd = [sys.executable, "-IBS", str(HERE / "checks.py"), key, mode, str(stage), str(choice)]
        out = subprocess.check_output(cmd,
                                      cwd=root, encoding="utf-8", env={"HOME": folder, "TMPDIR": folder}, timeout=10)
        return json.loads(out)


def calibrate(files):
    results = {}
    for key in TARGETS:
        parent = run(files, key, files[key + "-base.py"])
        fixed = run(files, key, files[key + "-fix.py"])
        if (parent.keys() != fixed.keys() or all(parent.values()) or not any(parent.values())
                or not all(fixed.values())):
            raise ValueError(f"Upstream tests fail calibration for {key}: {parent} -> {fixed}")
        results[key] = {"checks": len(fixed), "failed_before": [k for k in parent if not parent[k]]}
    return results


if __name__ == "__main__":
    if __package__:
        print(json.dumps(calibrate(load(Path(sys.argv[1]))), indent=2))
    else:
        print(json.dumps(run_tests(sys.argv[1]), sort_keys=True))
