"""Destructive operations use disposable databases and recovery folders."""
from contextlib import closing
import json
import sqlite3

from nago_launcher import config, db, optiscaler, recovery, removal
from profile_case import ProfileCase


class RecoveryTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "recovery"
        config.save_config({"theme": "light"})

    def game(self):
        db.init_db()
        con = self.connect()
        con.execute("INSERT INTO games(name,exe_path,playtime_minutes,fps_limiter) "
                    "VALUES('Demo','game.exe',782,1)")
        con.commit()
        return db.db_get_game(1)

    def test_idle_startup_edits_and_session_do_not_snapshot(self):
        self.game()
        config.merge_save_config({"theme": "dark"})
        con = self.connect()
        con.execute("UPDATE games SET last_played=datetime('now'),playtime_minutes=810")
        con.commit()
        db.init_db()
        self.assertFalse(self.folder.exists())

    def test_removal_captures_wal_before_delete(self):
        game = self.game()
        con = self.connect()
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("UPDATE games SET playtime_minutes=900")
        con.commit()
        removal.remove_row(game)
        self.assertIsNone(db.db_get_game(1))
        folder, = self.folder.iterdir()
        with closing(sqlite3.connect(folder / "games.db")) as saved:
            self.assertEqual(saved.execute("SELECT playtime_minutes FROM games").fetchone(), (900,))
        self.assertEqual(json.loads((folder / "config.json").read_bytes()), {"theme": "light"})
        self.assertEqual(json.loads((folder / "metadata.json").read_bytes())["reason"], "remove-game")
        for path in [folder, *folder.iterdir()]:
            self.assertFalse(path.stat().st_mode & 0o077)

    def test_migration_keeps_original_schema_once(self):
        self.game()
        con = self.connect()
        con.execute("DROP TRIGGER preserve_games_playtime")
        con.commit()
        db.init_db()
        db.init_db()
        folder, = self.folder.iterdir()
        with closing(sqlite3.connect(folder / "games.db")) as saved:
            self.assertFalse(saved.execute("SELECT 1 FROM sqlite_master WHERE name='preserve_games_playtime'").fetchone())

    def test_deduplicate_rotate_and_preserve_unrelated_files(self):
        self.game()
        first = recovery.snapshot("delete-prefix")
        self.assertEqual(first, recovery.snapshot("delete-prefix"))
        (self.folder / "personal").mkdir()
        for i in range(10):
            config.merge_save_config({"revision": i})
            recovery.snapshot("delete-prefix")
        self.assertFalse(first.exists())
        self.assertTrue((self.folder / "personal").is_dir())
        self.assertEqual(len(list(self.folder.glob("*/metadata.json"))), 10)
        before = set(self.folder.iterdir())
        config.merge_save_config({"revision": 99})
        self.replace(recovery, "_matches", return_value=False)
        with self.assertRaises(OSError):
            removal.remove_row(db.db_get_game(1))
        self.assertEqual(set(self.folder.iterdir()), before)
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 782)

    def test_bad_copy_is_not_reused(self):
        self.game()
        first = recovery.snapshot("delete-prefix")
        (first / "games.db").write_bytes(b"bad")
        self.assertNotEqual(first, recovery.snapshot("delete-prefix"))

    def test_explicit_resets_preserve_original_settings(self):
        self.game()
        config.save_config({})
        first, = self.folder.iterdir()
        self.assertEqual(json.loads((first / "config.json").read_bytes()), {"theme": "light"})
        self.replace(optiscaler, "_game_data_dir", return_value=self.root)
        self.replace(optiscaler, "_load_state", return_value={})
        ini = self.root / "OptiScaler.ini"
        ini.write_text("custom")
        self.assertEqual(optiscaler.optiscaler_reset_ini(1), "")
        self.assertFalse(ini.exists())
        saved, = self.folder.glob("*/OptiScaler.ini")
        self.assertEqual(saved.read_text(), "custom")

    def test_failed_migration_copy_rolls_back(self):
        self.game()
        con = self.connect()
        con.execute("DROP TRIGGER preserve_games_playtime")
        con.commit()
        self.replace(recovery, "_matches", return_value=False)
        with self.assertRaises(OSError):
            db.init_db()
        self.assertFalse(con.execute("SELECT 1 FROM sqlite_master WHERE name='preserve_games_playtime'").fetchone())
        self.assertFalse(list(self.folder.iterdir()))

    def test_history_move_and_confirmed_removal(self):
        from unittest.mock import Mock
        from nago_launcher import pages
        hid = removal.history_add(self.game(), remove=True)
        page = Mock()
        page._rows = removal.history_rows()
        box = self.replace(pages, "NAGOMessageBox")
        box.return_value.result_label.return_value = "Cancel"
        pages.HistoryPage._remove(page, hid)
        self.assertEqual(len(list(self.folder.iterdir())), 1)
        box.return_value.result_label.return_value = "Remove"
        pages.HistoryPage._remove(page, hid)
        self.assertFalse(removal.history_rows())
        first, second = sorted(self.folder.iterdir())
        with closing(sqlite3.connect(first / "games.db")) as before:
            self.assertEqual(before.execute("SELECT name FROM games").fetchone(), ("Demo",))
        with closing(sqlite3.connect(second / "games.db")) as saved:
            self.assertEqual(saved.execute("SELECT name FROM history").fetchone(), ("Demo",))
