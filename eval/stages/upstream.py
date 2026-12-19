"""Run the affected upstream test modules with pinned fixtures in a disposable pytest environment."""

import argparse
import ast
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

from eval.repairs.source import _git, target, write_tree
from .cases import STORIES
from .continuation import tasks
from .longitudinal import checked, score
from .protocol import apply
from .replay import grade, reviewed
from .sessions import sessions
from .source import controls, snapshots, tree

SUITES = {
    "packaging": (
        "test_specifiers",
        ("TestSpecifierSet.test_filter_exclusionary_bridges", "TestSpecifierSet.test_contains_exclusionary_bridges"),
        ("TestSpecifierSet.test_arbitrary_equality_is_intersection_preserving",),
    ),
    "tinydb": ("test_utils", ("test_lru_cache_set_update",), ("test_lru_cache_falsy_values_bug",)),
    "sqlparse": (
        "test_split", ("test_split_begin_end_semicolons", "test_split_begin_end_procedure"),
        ("test_split_begin_transaction", "test_split_begin_transaction_formatted"),
    ),
    "marshmallow": (
        "test_decorators", ("TestValidatesSchemaDecorator.test_data_key_is_used_in_errors_dict",),
        ("test_post_load_method_that_appends_to_data",),
    ),
}


def fixture(root, story, stage, *, continuation=False):
    """Keep the full test file. On the edited branch add only the new second-stage functions."""
    filename, _, second = SUITES[story.name]
    path = f"tests/{filename}.py"
    revision = story.fixes[stage - 1]

    def read(name, rev=revision):
        return _git(root / (story.name + ".git"), "cat-file", "blob", f"{rev}:{name}").decode()

    text = read(path)
    files = {"tests/__init__.py": "", path: text}
    if story.name == "packaging":
        # Only this literal is imported from the neighboring suite, which also imports pretend.
        tree = ast.parse(read("tests/test_version.py"))
        stmt, = [n for n in tree.body if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", None) == "VERSIONS"]
        files["tests/test_version.py"] = "VERSIONS = " + repr(ast.literal_eval(stmt.value)) + "\n"
    if story.name == "sqlparse":
        files["tests/conftest.py"] = read("tests/conftest.py")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith(".sql"):
                if Path(node.value).name != node.value:
                    raise ValueError("Unexpected fixture name")
                name = "tests/files/" + node.value
                files[name] = read(name)
    if continuation:
        if stage != 1:
            raise ValueError("Continuation must use the first-stage source")
        later = read(path, story.fixes[1])
        for name in second:
            fn = target(later, name)
            first = min([fn.lineno, *(n.lineno for n in fn.decorator_list)])
            if "." in name:
                files[path] += "\n\nclass TestNext:\n"
            files[path] += "\n" + "\n".join(later.splitlines()[first - 1:fn.end_lineno]) + "\n"
    return files


def check(story, files, suite, *, modules=()):
    """Import the snapshot before pytest so the test runner's own packaging never shadows it."""
    with tempfile.TemporaryDirectory(prefix="stage-upstream-") as tmp:
        folder = Path(tmp).resolve()
        write_tree(folder, {**files, **suite})
        filenames = [f"tests/{m}.py" for m in (modules or (SUITES[story.name][0],))]
        runner = (
            "from pathlib import Path\nimport importlib, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "package = importlib.import_module(sys.argv[2])\n"
            "assert Path(package.__file__).resolve().parent == Path(sys.argv[1]) / sys.argv[2]\n"
            "import pytest\n"
            "raise SystemExit(pytest.main(['-q','-p','no:cacheprovider','--junitxml=result.xml',*sys.argv[3:]]))"
        )
        process = subprocess.run(
            [sys.executable, "-PsB", "-c", runner, str((folder / story.package).parent), story.name, *filenames],
            cwd=tmp, timeout=45, capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={"HOME": tmp, "TMPDIR": tmp, "TZ": "UTC", "PYTHONHASHSEED": "0",
                 "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        if process.returncode not in (0, 1) or not (folder / "result.xml").is_file():
            raise RuntimeError((process.stdout + process.stderr)[-1100:])
        cases = ElementTree.parse(folder / "result.xml").findall(".//testcase")
        result = {c.attrib["classname"] + "." + c.attrib["name"]: c.find("failure") is None for c in cases}
        if (not result or len(result) != len(cases) or (process.returncode == 0) != all(result.values())
                or any(c.find("error") is not None or c.find("skipped") is not None for c in cases)):
            raise RuntimeError("Incomplete upstream test output: " + process.stdout[-650:])
        return result


def new_tests(story, stage, inventory):
    names = {selector.split(".")[-1] for selector in SUITES[story.name][stage]}
    return {name for name in inventory if name.split("[", 1)[0].rsplit(".", 1)[-1] in names}


def baseline(root, story, trees, stage):
    if trees is None:
        suite = fixture(root, story, 1, continuation=True)
        original, fixed = (tree(root, story, rev) for rev in story.fixes)
    else:
        suite = fixture(root, story, stage)
        original, fixed = trees[story.bases[stage - 1]], trees[story.fixes[stage - 1]]
    before = check(story, original, suite)
    after = check(story, fixed, suite)
    new = new_tests(story, stage, after)
    bad = {k for k, passed in before.items() if not passed}
    if before.keys() != after.keys() or not bad or not bad <= new or not all(after.values()):
        raise ValueError(f"Calibration failed for {story.name} {stage}: {list(bad - new)[:5]}")
    return suite, after, {"total": len(after), "new": len(new), "parent_failures": len(bad)}


def assess(story, files, row, module, *, continuation=False):
    suite, expected, _ = module
    if row["edits"] == [] and not continuation:
        return {"status": "abstained"}
    try:
        edited = apply(story, files, row["ask"], row["edits"])
    except (ValueError, SyntaxError):
        return {"status": "invalid"}
    actual = check(story, edited, suite)
    if actual.keys() != expected.keys():
        raise ValueError("Test inventory changed")
    failed = {name for name in actual if not actual[name]}
    added = new_tests(story, row["stage"], expected)
    return {"status": "failed" if failed else "passed",
            "new": sorted(failed & added), "existing": sorted(failed - added)}


def combined(records, local, upstream):
    if local.keys() != upstream.keys():
        raise ValueError("Mismatched test cohorts")
    counts = {}
    for key, result in upstream.items():
        row = records[key]
        group = counts.setdefault(row["policy"], {})
        item = group.setdefault(row["model"], {"tasks": 0, "hidden": 0, "module": 0, "both": 0})
        item["tasks"] += 1
        item["hidden"] += local[key]["passed"]
        item["module"] += result["status"] == "passed"
        item["both"] += local[key]["passed"] and result["status"] == "passed"
    return counts


def evaluate(root, continuation=False):
    records = checked() if continuation else reviewed()
    calibration, results, local = {}, {}, {}
    if continuation:
        modules = {}
        for task in tasks(root, records=records):
            story, files, row = task.story, task.files, task.row
            if story.name not in modules:
                modules[story.name] = baseline(root, story, None, 2)
                calibration[story.name] = modules[story.name][-1]
            local[row["id"]] = score(story, files, row, task.before, task.expected)
            results[row["id"]] = assess(story, files, row, modules[story.name], continuation=True)
    else:
        for index, story in enumerate(STORIES):
            trees = snapshots(root, story)
            expected = controls(story, trees)
            modules = [baseline(root, story, trees, stage) for stage in (1, 2)]
            calibration[story.name] = [item[-1] for item in modules]
            for session in sessions(index, trees, records=records):
                row = session.row
                if row["stage"]:
                    offset = row["stage"] - 1
                    files = trees[story.bases[offset]]
                    local[row["id"]] = grade(story, files, row, expected[offset])
                    results[row["id"]] = assess(story, files, row, modules[offset])
    return {"controls": calibration, "tested": len(results), "scores": combined(records, local, results),
            "hidden_failed": {k: v for k, v in local.items() if not v["passed"]},
            "failed": {k: v for k, v in results.items() if v["status"] != "passed"}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    parser.add_argument("--continuation", action="store_true")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.repos, args.continuation), indent=2, sort_keys=True))
