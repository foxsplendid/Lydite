"""Explicit host metadata selection for runtime-dependent observations."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest.mock import patch

from lydite import runtime_manifest as manifest


class RuntimeManifestTests(unittest.TestCase):
    def test_default_and_scoped_metadata(self):
        with patch.object(manifest.metadata, "version", return_value="1.0rc1+local.2") as version:
            self.assertEqual(manifest.build_manifest(), {
                "python": sys.version.split()[0], "unicode": unicodedata.unidata_version,
                "categories": {}, "packages": {},
            })
            version.assert_not_called()
            report = manifest.build_manifest(points=[0x61], packages=["Demo_Pkg", "demo.pkg"])
            version.assert_called_once_with("demo-pkg")
            self.assertEqual(report["packages"], {"demo-pkg": "1.0rc1+local.2"})
            self.assertEqual(report["categories"], {"U+0061": "Ll"})

    def test_invalid_metadata_is_distinct_from_missing_distribution(self):
        for value in (None, "", "unknown", "1.2\nprivate", "1.0+../../private"):
            with self.subTest(value=value), patch.object(manifest.metadata, "version", return_value=value):
                with self.assertRaisesRegex(ValueError, "version"):
                    manifest.build_manifest(packages=["demo"])

    def test_module_and_isolated_script(self):
        script = Path(manifest.__file__).resolve()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "demo_pkg-2.0.dist-info"
            dist.mkdir()
            (dist / "METADATA").write_text("Name: demo-pkg\nVersion: 2.0\nAuthor: Private\n")
            (root / "demo_pkg.py").write_text("raise RuntimeError('Unexpected package import')\n")
            env = {"HOME": tmp, "TMPDIR": tmp, "PYTHONPATH": tmp, "USER": "Private"}
            args = ["--point", "U+1c8a", "--package", "demo.pkg", "--package", "lydite-absent-fixture"]
            module = [sys.executable, "-B", "-S", "-m", "lydite.runtime_manifest"]
            output = subprocess.check_output([*module, *args], cwd=script.parents[1], env=env, text=True)
            expected = manifest.build_manifest(points=[0x1C8A])
            expected["packages"] = {"demo-pkg": "2.0", "lydite-absent-fixture": None}
            self.assertEqual(json.loads(output), expected)
            self.assertNotIn(tmp, output)
            self.assertNotIn("Private", output)
            isolated = [sys.executable, "-I", "-B", str(script)]
            output = subprocess.check_output([*isolated, "--point", "U+1C8A"], cwd=tmp, env=env, text=True)
            self.assertEqual(json.loads(output), manifest.build_manifest(points=[0x1C8A]))
            for flag, value in (("--point", "U+D800"), ("--point", "U+110000"), ("--point", "XYZ"),
                                ("--package", "../demo"), ("--package", "demo==1")):
                result = subprocess.run([*isolated, flag, value], cwd=tmp, env=env, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
