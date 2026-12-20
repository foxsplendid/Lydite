"""Offline scoring of trusted historical fixtures and reviewed patch records only."""

import ast
import contextlib
import io
import sys
import types
import unittest


def check_wrap(tree, fixtures, stage):
    """Run the upstream wrapping suites, excluding unrelated indent/dedent changes."""
    module = types.ModuleType("textwrap")
    exec(compile(tree["textwrap.py"], "textwrap.py", "exec"), module.__dict__)
    cases = types.ModuleType("upstream")
    file = "wrap-tests.py" if stage == 1 else "wrap-end-tests.py"
    original = sys.modules.get("textwrap")
    sys.modules["textwrap"] = module
    try:
        exec(compile(fixtures[file], file, "exec"), cases.__dict__)
    finally:
        if original is None:
            del sys.modules["textwrap"]
        else:
            sys.modules["textwrap"] = original
    names = ("WrapTestCase", "MaxLinesTestCase", "LongWordTestCase",
             "LongWordWithHyphensTestCase", "ShortenTestCase")
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(getattr(cases, n)) for n in names)
    result = unittest.TestResult()
    with contextlib.redirect_stdout(io.StringIO()):
        suite.run(result)
    failed = [t.id() for t, _ in result.errors + result.failures]
    if result.skipped or not result.testsRun:
        raise ValueError("Incomplete CPython test run")
    return {"checks": result.testsRun, "failed": sorted(failed)}


def check_ansi(tree, fixtures, stage):
    """Exercise ANSI behavior against pinned Colorama outputs and check its public re-export."""
    current, reference = {}, {}
    exec(compile(tree["ansi.py"], "ansi.py", "exec"), current)
    exec(compile(fixtures["ansi-end.py"], "reference.py", "exec"), reference)
    public = {a.name for node in ast.parse(tree["__init__.py"]).body if isinstance(node, ast.ImportFrom)
              and node.level == 1 and node.module == "ansi" for a in node.names if not a.asname}
    checks = {"exports": {"Fore", "Back", "Style", "Cursor"} <= public}
    for prop in ("Fore", "Back", "Style"):
        checks[prop] = prop in current and vars(current[prop]) == vars(reference[prop])
    calls = [(m, a, {}) for m in ("Cursor.UP", "Cursor.BACK", "Cursor.FORWARD", "Cursor.DOWN")
             for a in [(), (1,), (17,)]]
    if stage >= 2:
        calls += [("Cursor.POS", a, kw) for a, kw in [
            ((), {}), ((7,), {}), ((9, 3), {}), ((), {"x": 8, "y": 5}), ((), {"y": 4}),
        ]]
        calls += [(m, a, {}) for m in ("clear_screen", "clear_line") for a in [(), (0,), (1,), (2,)]]
    if stage >= 3:
        calls += [("set_title", (s,), {}) for s in ("", "demo", "caf\u00e9")]

    def run(namespace, name, args, kwargs):
        obj = namespace
        for part in name.split("."):
            obj = obj[part] if isinstance(obj, dict) else getattr(obj, part)
        return obj(*args, **kwargs)

    for name, args, kw in calls:
        key = f"{name}{args}{kw}"
        expect = run(reference, name, args, kw)
        try:
            checks[key] = run(current, name, args, kw) == expect
        except (KeyError, AttributeError, TypeError, ValueError):
            checks[key] = False
    return {"checks": len(checks), "failed": sorted(k for k, ok in checks.items() if not ok)}


def score(case, tree, fixtures, stage):
    return (check_wrap if case == "wrap" else check_ansi)(tree, fixtures, stage)
