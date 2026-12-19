"""Run desktop and storage tests in a fresh interpreter.

NAGO freezes profile paths on import. Patching HOME after importing another
test module could run migrations and pending wipes against a real library.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ProfileSuite(unittest.TestCase):
    def test_isolated_profile(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, XDG_DATA_HOME=home + "/data", XDG_CACHE_HOME=home + "/cache",
                       XDG_CONFIG_HOME=home + "/config", QT_QPA_PLATFORM="offscreen",
                       QT_SCALE_FACTOR=os.environ.get("QT_SCALE_FACTOR", "1"),
                       PATH=home + "/bin", LANG="C.UTF-8", NAGO_TEST_HOME=home)
            result = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests/isolated",
                 "-p", "cases_*.py", "-v"],
                cwd=repo, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                # The isolated suite runs ~100 s on a normal machine (245 tests);
                # 60 s timed it out once it grew. Generous so a busy CPU passes.
                timeout=600,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("Ran 0 tests", result.stdout)
            print(result.stdout.strip())
