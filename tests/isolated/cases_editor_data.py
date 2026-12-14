"""Game editor persistence against a temporary SQLite library."""
import sqlite3

from nago_launcher import db, editor_data
from profile_case import ProfileCase


class EditorDataTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.con.executemany(
            "INSERT INTO games(name, game_type, exe_path, install_dir, proton_path) VALUES (?,?,?,?,?)",
            [("Demo", "proton", "demo.exe", "/Demo/", "GE-Proton"),
             ("Steam", "steam", "321", "/Steam", ""),
             ("Linux", "native", "start.sh", "/Linux", "")])
        self.con.commit()

    def test_import_identity_and_prefix_owner(self):
        self.assertEqual(editor_data.import_index(),
                         ({"321"}, {"demo.exe", "start.sh"}, {"/Demo", "/Linux"}))
        self.assertTrue(editor_data.has_executable("321"))
        self.assertFalse(editor_data.has_executable("32"))
        self.assertEqual({row[0] for row in editor_data.prefix_candidates()}, {1, 2})
        self.assertEqual(editor_data.owner_proton(1), "GE-Proton")
        self.assertEqual(editor_data.owner_proton(999), "")

    def test_fresh_playtime_and_rating(self):
        self.assertEqual(editor_data.playtime(1), (0, 0, ""))
        self.assertEqual(editor_data.rating(1), 0)
        self.con.execute("UPDATE games SET playtime_minutes=64, last_session_minutes=8, "
                         "last_played='today', rating=4.5 WHERE id=1")
        self.con.commit()
        self.assertEqual(editor_data.playtime(1), (64, 8, "today"))
        self.assertEqual(editor_data.rating(1), 4.5)

    def test_backup_clears_only_requested_fields(self):
        editor_data.update_backup(1, title="Demo", last_backup="yesterday", confirmed=1,
                                  use_ludusavi=1, backup_summary="manual", last_auto_backup="today",
                                  auto_backup_summary="auto", custom_save_paths='["/saves"]')
        editor_data.update_backup(1, title="", confirmed=0, use_ludusavi=0)
        self.assertEqual(editor_data.backup_match(1), ("", 0))
        self.assertEqual(editor_data.backup_summary(1)[3:], ("manual", "today", "auto"))
        self.assertEqual(editor_data.backup_list_key(1)[1], '["/saves"]')
        self.assertEqual(db.db_get_game(1)["use_ludusavi"], 0)
        with self.assertRaises(sqlite3.DatabaseError):
            editor_data.update_backup(999, custom_save_paths="[]")

    def test_failed_backup_update_preserves_previous_match(self):
        editor_data.update_backup(1, title="old", confirmed=1)
        self.con.execute("CREATE TRIGGER reject_match BEFORE UPDATE OF ludusavi_confirmed ON games "
                         "BEGIN SELECT RAISE(ABORT, 'full'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            editor_data.update_backup(1, title="new", confirmed=0)
        self.assertEqual(editor_data.backup_match(1), ("old", 1))

    def test_artwork_change_keeps_untouched_columns_and_discards_failed_work(self):
        editor_data.set_art_source(1, "hero", "source")
        with editor_data.artwork_change(1) as change:
            change.hero_path = "hero.jpg"
            change.banner_pos = 0
            change.banner_zoom = 1.5
        with self.assertRaises(OSError):
            with editor_data.artwork_change(1) as change:
                change.hero_path = "-"
                raise OSError("file move failed")
        with editor_data.artwork_change(1) as change:
            change.cover_path = "cover.png"
        game = db.db_get_game(1)
        self.assertEqual((game["hero_src"], game["hero_path"], game["cover_path"]),
                         ("source", "hero.jpg", "cover.png"))
        self.assertEqual((game["banner_pos"], game["banner_zoom"]), (0, 1.5))
