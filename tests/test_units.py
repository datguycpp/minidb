import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(ROOT, "deploy")
UNITS = ("minidb-pair-night.service", "minidb-pair-afternoon.service")


class InstalledUnitDriftTest(unittest.TestCase):
    """The supervision has to be provable, not asserted: the copy that runs must be the committed copy.

    This is the drift that nearly re-armed the 10-second restart loop -- installed units from 11-23 carried
    `Restart=always` while `deploy/` carried `on-failure`. A stopping watcher exits 0, so `always` would have
    restarted it into the same refusal every ten seconds: the 1,583-launch pattern one layer below the code
    that fixed it.
    """

    def installed_dir(self):
        return os.environ.get("MINIDB_UNIT_DIR", os.path.expanduser("~/.config/systemd/user"))

    def test_every_committed_unit_is_installed_byte_for_byte(self):
        installed = self.installed_dir()
        for name in UNITS:
            with self.subTest(unit=name):
                committed = os.path.join(DEPLOY, name)
                live = os.path.join(installed, name)
                self.assertTrue(os.path.exists(committed), "deploy/%s is missing" % name)
                if not os.path.exists(live):
                    self.skipTest("%s is not installed on this machine (install with: make pair-units)" % name)
                with open(committed, "rb") as handle:
                    committed_bytes = handle.read()
                with open(live, "rb") as handle:
                    live_bytes = handle.read()
                self.assertEqual(committed_bytes, live_bytes,
                                 "%s differs from deploy/%s — reinstall with: make pair-units" % (name, name))

    def test_the_restart_policy_is_on_failure_not_always(self):
        # The policy is the load-bearing line, not the file's existence.
        for name in UNITS:
            with self.subTest(unit=name):
                with open(os.path.join(DEPLOY, name)) as handle:
                    text = handle.read()
                self.assertIn("Restart=on-failure", text)
                self.assertNotIn("Restart=always", text.replace("Restart=always would", ""))


class InstallTargetTest(unittest.TestCase):
    def test_make_pair_units_installs_into_a_parameterised_directory(self):
        # The target exists and honours MINIDB_UNIT_DIR, so "installed == committed" can be tested without
        # touching the real user unit directory.
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(["make", "pair-units"], cwd=ROOT, capture_output=True, text=True,
                                    env=dict(os.environ, MINIDB_UNIT_DIR=directory))
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in UNITS:
                target = os.path.join(directory, name)
                self.assertTrue(os.path.exists(target), "%s was not installed" % name)
                with open(os.path.join(DEPLOY, name), "rb") as handle:
                    committed = handle.read()
                with open(target, "rb") as handle:
                    self.assertEqual(handle.read(), committed)
                os.unlink(target)


if __name__ == "__main__":
    unittest.main()
