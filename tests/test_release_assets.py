import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_ASSETS = {"MoodleMCP.exe", "MoodleMCP-macos.dmg", "MoodleMCP-linux"}


class ReleaseWorkflowAssetTests(unittest.TestCase):
    """The published release must contain exactly the three installers:
    MoodleMCP.exe (Windows), MoodleMCP-macos.dmg (macOS), MoodleMCP-linux."""

    def setUp(self):
        with open(REPO_ROOT / ".github" / "workflows" / "release.yml",
                  encoding="utf-8") as handle:
            self.workflow = yaml.safe_load(handle)

    def _published_assets(self):
        steps = self.workflow["jobs"]["release"]["steps"]
        publish = next(s for s in steps if s.get("name") == "Publish GitHub release")
        run = publish["run"]
        verify = next(s for s in steps if s.get("name") == "Verify release assets")
        return run, verify["run"]

    def test_verify_and_publish_cover_exactly_the_three_assets(self):
        run, verify = self._published_assets()
        for asset in EXPECTED_ASSETS:
            self.assertIn(asset, verify)
            self.assertIn(asset, run)
        # no zip/appcast leftovers
        self.assertNotIn("MoodleMCP-macos.zip", run)
        self.assertNotIn("appcast", run)

    def test_macos_job_uploads_only_the_dmg(self):
        steps = self.workflow["jobs"]["macos"]["steps"]
        artifact = next(s for s in steps
                        if str(s.get("uses", "")).startswith("actions/upload-artifact"))
        path = artifact["with"]["path"]
        self.assertIn("MoodleMCP-macos.dmg", path)
        self.assertNotIn(".zip", path)
        self.assertNotIn("appcast", path)

    def test_publish_is_idempotent_for_repushed_tags(self):
        # A re-pushed tag must not fail at `gh release create` (already exists).
        run, _ = self._published_assets()
        self.assertIn("gh release view", run)
        self.assertIn("--clobber", run)

    def test_updater_asset_names_match_the_release_assets(self):
        from moodle_mcp import updater
        self.assertEqual(updater.RELEASE_ASSET_NAMES["win32"], "MoodleMCP.exe")
        self.assertEqual(updater.RELEASE_ASSET_NAMES["darwin"], "MoodleMCP-macos.dmg")
        self.assertEqual(updater.RELEASE_ASSET_NAMES["linux"], "MoodleMCP-linux")


if __name__ == "__main__":
    unittest.main()
