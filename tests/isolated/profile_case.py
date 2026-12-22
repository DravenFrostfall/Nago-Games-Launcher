"""Shared fixtures for tests/test_profiles.py's disposable interpreter."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from nago_launcher.threads import _NAGOThread
from nago_launcher import config as profile, db


class ProfileCase(unittest.TestCase):
    def replace(self, *args, **kwargs):
        change = patch.object(*args, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        home = Path(os.environ["NAGO_TEST_HOME"])
        self.assertEqual(Path.home(), home)
        self.assertTrue(db.DB_PATH.is_relative_to(home))
        self.assertTrue(profile.CFG_PATH.is_relative_to(home))
        tmp = tempfile.TemporaryDirectory(dir=home)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.replace(db, "DB_PATH", self.root / "games.db")
        self.replace(profile, "CFG_PATH", self.root / "config.json")
        self.replace(profile, "_config_cache", None)

    def connect(self):
        con = db.db_con()
        self.addCleanup(con.close)
        return con


class DesktopCase(ProfileCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        # Measure with the app's own font, as app._run_app loads it. Otherwise
        # widths depend on whatever font the computer falls back to.
        from nago_launcher.icons import _load_inter_font, _load_phosphor_font
        _load_inter_font()
        _load_phosphor_font()

    def setUp(self):
        super().setUp()
        # Runs before the temporary folder goes: a worker still using the
        # database would put files back while it's being deleted.
        self.addCleanup(self._finish_workers, set(threading.enumerate()))
        db.init_db()

    @staticmethod
    def _finish_workers(before):
        for worker in list(_NAGOThread._running):
            worker.wait(10_000)
        for thread in set(threading.enumerate()) - before - {threading.current_thread()}:
            # Qt's threads appear here as dummies, which can't be joined.
            if not isinstance(thread, threading._DummyThread):
                thread.join(5)
