"""Optional cross-check of unchanged upstream regression functions in small import harnesses."""

import argparse
import ast
from collections import Counter
from pathlib import Path
import subprocess
import sys
import tempfile
import warnings
from xml.etree import ElementTree

from .cases import CASES
from .grade import patch
from .replay import reviewed
from .source import _git, snapshots, write_tree

# Only import the modules used by each selected test. Avoid running upstream packaging,
# unrelated conftest hooks or test modules that import removed Python 2 compatibility APIs.
HARNESS = {
    "more-itertools": ("from more_itertools import more as mi\nfrom unittest import TestCase",
                       ("UniqueInWindowTests",)),
    "humanize": ("import pytest\nfrom humanize import filesize as humanize", ("test_naturalsize",)),
    "boltons": ("from datetime import date\nfrom boltons.timeutils import daterange", ("test_daterange_years_step",)),
    "schedule": ("import datetime, mock, schedule, unittest\nfrom schedule import every, ScheduleValueError",
                 ("make_mock_job", "mock_datetime", "SchedulerTests.setUp", "SchedulerTests.test_at_time_hour")),
    "cachetools": ("import unittest\nfrom cachetools import TTLCache",
                   ("Timer", "TTLCacheTest.test_ttl_expire", "TTLCacheTest.test_ttl_datetime")),
    "python-semver": ("import pytest\nfrom semver.version import Version", ("test_compare_with_subclass",)),
    "toolz": ("from collections.abc import Mapping\nfrom toolz.dicttoolz import merge, merge_with",
              ("test_merge_with_non_dict_mappings",)),
    "click": ("import pytest, click\nfrom click.testing import CliRunner\n"
              "@pytest.fixture\ndef runner():\n    return CliRunner()", ("test_usage_show_choices",)),
}


def fixture(root: Path, case) -> str:
    name = case.repo.split("/")[1]
    header, names = HARNESS[name]
    source = _git(root / f"{name}.git", "cat-file", "blob", f"{case.fix}:{case.upstream_test}").decode()
    tree = ast.parse(source)
    parts = [header]
    current = None
    for selector in names:
        node = tree
        for part in selector.split("."):
            node, = [item for item in node.body if getattr(item, "name", "") == part]
        if "." in selector and current != selector.split(".")[0]:
            current = selector.split(".")[0]
            parts.append(f"class {current}(unittest.TestCase):")
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        parts.append("\n".join(source.splitlines()[start - 1:node.end_lineno]))
    return "\n\n".join(parts) + "\n"


def check(code: dict, test: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="repair-regression-") as folder:
        path = Path(folder)
        write_tree(path, {**code, "test_upstream.py": test})
        runner = (
            "import pytest,sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "raise SystemExit(pytest.main(['-q','-p','no:cacheprovider','--junitxml=checks.xml','test_upstream.py']))"
        )
        proc = subprocess.run(
            [sys.executable, "-IB", "-c", runner, str(path / "src" if (path / "src").is_dir() else path)],
            cwd=folder, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
            env={"HOME": folder, "TMPDIR": folder, "TZ": "UTC", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        if proc.returncode not in (0, 1):
            raise RuntimeError((proc.stdout + proc.stderr)[-1200:])
        items = ElementTree.parse(path / "checks.xml").findall(".//testcase")
        passed = {t.attrib["name"]: t.find("failure") is None for t in items}
        if (not passed or len(passed) != len(items)
                or any(t.find("error") is not None or t.find("skipped") is not None for t in items)
                or (proc.returncode == 0) != all(passed.values())):
            raise RuntimeError("Incomplete upstream test output")
        return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", type=Path)
    args = parser.parse_args()
    warnings.filterwarnings("ignore", message="invalid escape sequence", category=SyntaxWarning)
    trial = reviewed()
    totals = Counter()
    for case in CASES:
        trees = snapshots(args.repos, case)
        test = fixture(args.repos, case)
        original = trees[case.base]
        before, after = check(original, test), check(trees[case.fix], test)
        if before.keys() != after.keys() or all(before.values()) or not all(after.values()):
            raise ValueError(f"Upstream control failed for {case.repo}")
        cache, failed = {}, []
        reads = trial["cases"][case.repo]["reads"]
        for session, item in reads.items():
            code = patch(original[case.path], case.target, item["answer"])
            if code is None:
                failed.append(session)
                continue
            if code not in cache:
                cache[code] = check({**original, case.path: code}, test)
            if cache[code] != after:
                failed.append(session)
        counts = dict(checks=len(after), base_failures=sum(not t for t in before.values()),
                      distinct_patches=len(cache), submissions=len(reads), passed=len(reads) - len(failed))
        print(case.repo, counts, flush=True)
        totals.update(counts)
        if failed:
            raise ValueError(f"Upstream discrepancies in sessions {failed}")
    print("Total", dict(totals))


if __name__ == "__main__":
    main()
