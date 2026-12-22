# Regression tests

From the repository root, use a Python environment with NAGO's dependencies installed.

```sh
python3 -m unittest discover -s tests -v
QT_SCALE_FACTOR=1.5 python3 -m unittest discover -s tests -v
```

GitHub runs the whole suite after every push to `develop` and `main`, on Python
3.10 and 3.14 (`.github/workflows/tests.yml`). See the repository's Actions tab.

Run the standalone display, backup, Steam option and library rules without Qt
or a game database using `python3 -m unittest discover -s tests -p test_decisions.py -v`.

The outer run includes these checks, launch tests and one entry for the isolated suite.
The isolated suite prints its own results. To run just that suite, use
`python3 -m unittest discover -s tests -p test_profiles.py -v`.

NAGO resolves profile paths during import. The wrapper starts a fresh Python
process with a temporary home, an empty executable search path and offscreen Qt
before importing the launcher, one per file and several at a time. Keep tests that open dialogs, migrate databases
or inspect deletion targets in `isolated/cases_*.py` and use the wrapper.

These tests exercise Qt control state, SQLite saves and launch plans.
The lifecycle tests launch a temporary native shell script through a game card
and wait for the real process to exit. The tests simulate external runners, display capabilities and the backup tool. A passing
run cannot verify monitor switching, visual layout or real game startup time.
