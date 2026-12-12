"""The dependency oracle checks real forwarding, including options equal to their defaults."""

import sysconfig
import tempfile
import unittest
from pathlib import Path

from eval.handoff import runtime
from eval.handoff.cases import CASES


CASE = {"id": "x", "module": "packaging.utils", "symbol": "canonicalize_version",
        "flag": "strip_trailing_zero", "value": False, "args": [["1.0"], ["2.0.0"]]}


class HandoffRuntimeTests(unittest.TestCase):
    def test_adapter_forwards_only_supported_keywords(self):
        def modern(value, *, strip_trailing_zero=False):
            return value if not strip_trailing_zero else value.rstrip(".0")

        def legacy(value):
            return value

        for fn, supported in ((modern, True), (legacy, False)):
            with self.subTest(supported=supported):
                self.assertEqual(runtime._probe(fn, CASE, None),
                                 {"supported": supported, "passed": None, "checks": 2})
                self.assertEqual(runtime._probe(fn, CASE, [CASE["flag"]])["passed"], supported)
                self.assertEqual(runtime._probe(fn, CASE, [])["passed"], not supported)

    def test_bound_failure_is_a_fixture_error(self):
        def broken(value, *, strip_trailing_zero=None):
            if strip_trailing_zero is False and value == "2.0.0":
                raise TypeError("bug inside function")
            return value

        with self.assertRaisesRegex(TypeError, "inside function"):
            runtime._probe(broken, CASE, [])

    def test_declared_cases_and_patch_shape(self):
        runtime._validate(CASES, {c["id"]: [c["flag"]] for c in CASES})
        for patch in ({}, {"x": ["wrong"]}, {"x": [], "y": []}, {"x": "pass"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                runtime._validate([CASE], patch)
        for cases in ([CASE, CASE], [{**CASE, "module": "os"}], [{**CASE, "args": [[1], [1]]}],
                      [{**CASE, "module": "platformdirs", "symbol": "user_cache_dir",
                        "flag": "ensure_exists", "value": True}]):
            with self.subTest(cases=cases), self.assertRaises(ValueError):
                runtime._validate(cases, None)

    def test_corrupt_wheel_is_rejected_before_import(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fake.whl"
            path.write_bytes(b"incorrect release")
            with self.assertRaisesRegex(ValueError, "Unknown pip release"):
                runtime.verify(path, "unlisted")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                runtime.run(path, "24.0", [CASE])

    def test_interpreter_bundled_release_if_available(self):
        bundled = Path(sysconfig.get_path("stdlib")) / "ensurepip" / "_bundled"
        for version in runtime.WHEELS:
            wheel = bundled / f"pip-{version}-py3-none-any.whl"
            if wheel.is_file():
                observed = runtime.run(wheel, version, CASES)
                # F loses an option while C gains one. B and D are stable controls.
                self.assertEqual([observed[c]["supported"] for c in "BCDF"],
                                 [True, version != "24.0", False, version == "24.0"])
                correct = {c["id"]: [c["flag"]] if observed[c["id"]]["supported"] else [] for c in CASES}
                passed = runtime.run(wheel, version, CASES, correct)
                self.assertTrue(all(row["passed"] for row in passed.values()))
                return
        self.skipTest("No pinned pip wheel bundled with this interpreter")
