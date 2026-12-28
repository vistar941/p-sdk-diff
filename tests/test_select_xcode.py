import os
import plistlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import select_xcode as xcode


class XcodeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.apps = Path(temp.name)

    def bundle(self, name, version, build):
        path = self.apps / name
        (path / "Contents/Developer").mkdir(parents=True)
        (path / "Contents/version.plist").write_bytes(
            plistlib.dumps(
                {
                    "CFBundleShortVersionString": version,
                    "ProductBuildVersion": build,
                }
            )
        )
        return path.resolve()

    def choose(self, value):
        return xcode.select(xcode.Request.parse(value), self.apps)

    def test_channels_build_and_symlinks(self):
        beta = self.bundle("Xcode_27.3_beta_2.app", "27.3", "27C5035i")
        newer = self.bundle("Xcode-27.3.0-Beta.10.app", "27.3", "27C5100a")
        rc = self.bundle("Xcode_27.3_Release_Candidate.app", "27.3", "27C47")
        (self.apps / "Xcode_27.3.app").symlink_to(rc)
        self.assertEqual(self.choose("27.3 beta 2"), beta)
        self.assertEqual(self.choose("27.3-beta"), newer)
        self.assertEqual(self.choose("27.3 (27C5035i)"), beta)
        self.assertEqual(self.choose("27.3 RC"), rc)
        self.assertEqual(self.choose("27.3"), rc)
        self.assertEqual(self.choose("Xcode_27.3.app"), rc)
        self.assertIsNone(self.choose("27.3 stable"))
        stable = self.bundle("Xcode_27.3.0.app", "27.3", "27C48")
        self.assertEqual(self.choose("27.3"), stable)
        self.assertIsNone(self.choose("27.3 beta 3"))
        self.assertIsNone(self.choose("27.2"))

    def test_plan(self):
        self.assertEqual(xcode.Request.parse("16.4").runner, "macos-15")
        self.assertEqual(xcode.Request.parse("Xcode_26.4.app").runner, "macos-26")
        self.assertEqual(xcode.Request.parse("27.3 beta 2").runner, "xcode-27")
        for value in ("", "27", "27.3 Beta 2", "Xcode_27_beta_4.app", "28.0 RC"):
            xcode.Request.parse(value)
        for value in (
            "15.4",
            "25.0",
            "Xcode_17.4.app",
            "27.3 beta 0",
            "27.3 other",
            "27.3\ninvalid",
            "../../Xcode.app",
        ):
            with self.assertRaises(ValueError):
                xcode.Request.parse(value)

    @patch.dict(os.environ, XCODE_REQUEST="", GITHUB_JOB="attempt_01")
    @patch.object(sys, "argv", ["select_xcode.py", "find"])
    @patch.object(xcode.subprocess, "run")
    def test_old_runner_default_is_rejected(self, run):
        run.return_value.stdout = "Xcode 26.4\nBuild version 17E202"
        with self.assertRaisesRegex(SystemExit, "Unexpected Xcode"):
            xcode.main()
        run.assert_called_once()

    @patch.dict(os.environ, XCODE_REQUEST="27.3 beta 2")
    @patch.object(sys, "argv", ["select_xcode.py", "find"])
    @patch.object(xcode, "output")
    @patch.object(xcode, "select", return_value=None)
    @patch.object(xcode.subprocess, "run")
    def test_retry_only_on_miss(self, run, select, output):
        for n in range(1, 20):
            os.environ["GITHUB_JOB"] = f"attempt_{n:02d}"
            xcode.main()
            output.assert_called_with("missing", "true")
        os.environ["GITHUB_JOB"] = "attempt_20"
        with self.assertRaisesRegex(SystemExit, "all 20"):
            xcode.main()
        self.assertEqual(output.call_count, 19)
        self.assertEqual(select.call_count, 20)
        run.assert_not_called()
        run.return_value.stdout = "Xcode 27.3\nBuild version 27C5035i"
        select.return_value = self.apps / "Xcode.app"
        os.environ["GITHUB_ENV"] = str(self.apps / "env")
        xcode.main()
        output.assert_called_with("missing", "false")
        self.assertEqual(run.call_count, 2)
        self.assertIn("Xcode.app/Contents/Developer", (self.apps / "env").read_text())

    def test_job_chain(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/ios.yml").read_text()
        self.assertEqual(text.count("    steps: *attempt"), 19)
        self.assertEqual(text.count("    runs-on: ${{ needs.plan.outputs.runner }}"), 20)
        for i in range(2, 21):
            prev = f"attempt_{i - 1:02d}"
            self.assertIn(
                f"  attempt_{i:02d}:\n    needs: [plan, {prev}]\n    if: needs.{prev}.outputs.missing == 'true'",
                text,
            )
