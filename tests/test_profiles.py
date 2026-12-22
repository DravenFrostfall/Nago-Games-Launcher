"""Run desktop and storage tests in fresh interpreters, one per cases_*.py file.

NAGO freezes profile paths on import. Patching HOME after importing another
test module could run migrations and pending wipes against a real library.
The files share nothing, so they run side by side.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


def run_cases(name):
    with tempfile.TemporaryDirectory() as home:
        env = dict(HOME=home, XDG_DATA_HOME=home + "/data", XDG_CACHE_HOME=home + "/cache",
                   XDG_CONFIG_HOME=home + "/config", QT_QPA_PLATFORM="offscreen",
                   QT_SCALE_FACTOR=os.environ.get("QT_SCALE_FACTOR", "1"),
                   PATH=home + "/bin", LANG="C.UTF-8", NAGO_TEST_HOME=home)
        return subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests/isolated", "-p", name, "-v"],
            cwd=REPO, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            # The longest file takes about 30 s. Generous so a busy CPU passes.
            timeout=600,
        )


class ProfileSuite(unittest.TestCase):
    def test_isolated_profile(self):
        # Biggest first, so a long file never starts last and runs alone.
        names = [p.name for p in sorted((REPO / "tests/isolated").glob("cases_*.py"),
                                        key=lambda p: -p.stat().st_size)]
        self.assertTrue(names)
        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
            results = list(pool.map(run_cases, names))
        for name, result in zip(names, results):
            with self.subTest(name):
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertNotIn("Ran 0 tests", result.stdout)
                print(result.stdout.strip())
