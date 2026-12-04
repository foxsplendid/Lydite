import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TestCaptureRelease(unittest.TestCase):
    def test_capture_release_uses_an_independent_version_namespace(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release-capture.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("if: startsWith(github.event.release.tag_name, 'capture-v')", workflow)
        self.assertIn(
            'test "${{ github.event.release.tag_name }}" = "capture-v$version"',
            workflow,
        )
        self.assertIn("lydite-capture-*.zip", workflow)
        self.assertIn("lydite-capture-*.sha256", workflow)

    def test_capture_readme_documents_release_asset_without_repository_clone(self) -> None:
        readme = (ROOT / "browser-capture" / "README.md").read_text(encoding="utf-8")
        self.assertIn("capture-v1.0.0", readme)
        self.assertIn("The rest of the Lydite repository is not required", readme)


if __name__ == "__main__":
    unittest.main()
