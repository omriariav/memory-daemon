"""launchd stderr goes to logs/launchd.*.err.log, which the daemon rotates."""
import os
import plistlib
import re
import tempfile
import unittest
from pathlib import Path

from workspace_daemon import shell

LAUNCHD = Path(__file__).resolve().parents[1] / "launchd"


class TemplateTest(unittest.TestCase):
    def test_logs_folder_ships_in_the_checkout(self):
        # launchd cannot spawn a job whose log folder is missing.
        root = LAUNCHD.parent
        self.assertTrue((root / "logs" / ".gitkeep").is_file())
        ignore = (root / ".gitignore").read_text().splitlines()
        self.assertIn("logs/*", ignore)
        self.assertIn("!logs/.gitkeep", ignore)

    def test_stderr_goes_to_a_launchd_file_and_stdout_is_discarded(self):
        templates = sorted(LAUNCHD.glob("*.plist.template"))
        self.assertEqual(len(templates), 4)
        for path in templates:
            text = path.read_text()
            rendered = (text.replace("__REPO_DIR__", "/srv/repo")
                        .replace("__PYTHON__", "/usr/bin/python3")
                        .replace("__HOME__", "/home/test")
                        .replace("__MILA_RECORDINGS__", "/tmp/r.json"))
            # launchd tolerates "--" inside a comment, expat does not.
            rendered = re.sub(r"<!--.*?-->", "", rendered, flags=re.S)
            data = plistlib.loads(rendered.encode())
            # stdout repeats run.log; stderr holds what run.log never sees.
            self.assertEqual(data["StandardOutPath"], "/dev/null", path.name)
            err = data["StandardErrorPath"]
            self.assertTrue(
                err.startswith("/srv/repo/logs/launchd."), err)
            self.assertTrue(err.endswith(".err.log"), err)


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name)
        self.addCleanup(setattr, shell, "LOG_ROTATE_BYTES",
                        shell.LOG_ROTATE_BYTES)
        shell.LOG_ROTATE_BYTES = 100

    def test_a_large_launchd_log_rotates_and_a_small_one_stays(self):
        big = self.logs / "launchd.capture.err.log"
        small = self.logs / "launchd.maintenance.err.log"
        big.write_text("x" * 500)
        small.write_text("tiny")
        shell.rotate_launchd_logs(self.logs)
        self.assertFalse(big.exists())
        self.assertEqual(
            (self.logs / "launchd.capture.err.log.1").read_text(), "x" * 500)
        self.assertEqual(small.read_text(), "tiny")

    def test_files_are_owner_only_and_other_files_are_left_alone(self):
        log = self.logs / "launchd.mila.err.log"
        log.write_text("hi")
        os.chmod(log, 0o644)
        other = self.logs / "run.log"
        other.write_text("y" * 500)
        shell.rotate_launchd_logs(self.logs)
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(other.read_text(), "y" * 500)

    def test_backups_are_capped(self):
        log = self.logs / "launchd.capture.err.log"
        for n in range(shell.LOG_BACKUPS + 3):
            log.write_text(f"{n}" * 500)
            shell.rotate_launchd_logs(self.logs)
        backups = sorted(p.name for p in self.logs.glob("launchd.*"))
        self.assertEqual(len(backups), shell.LOG_BACKUPS)

    def test_a_symlink_is_skipped_not_followed(self):
        target = self.logs / "elsewhere.txt"
        target.write_text("z" * 500)
        os.chmod(target, 0o644)
        link = self.logs / "launchd.capture.err.log"
        link.symlink_to(target)
        shell.rotate_launchd_logs(self.logs)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertFalse((self.logs / "launchd.capture.err.log.1").exists())

    def test_a_missing_folder_never_raises(self):
        shell.rotate_launchd_logs(self.logs / "nope")

    def test_set_log_file_rotates_them_too(self):
        big = self.logs / "launchd.calendar.err.log"
        big.write_text("x" * 500)
        # set_log_file points the module's log at this folder: restore it.
        self.addCleanup(setattr, shell, "_log_file", shell._log_file)
        shell.set_log_file(self.logs / "run.log")
        self.assertTrue((self.logs / "launchd.calendar.err.log.1").exists())


if __name__ == "__main__":
    unittest.main()
