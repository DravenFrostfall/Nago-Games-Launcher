"""Drive real import widgets and the production insert with disposable profiles."""
import json
import sqlite3
from unittest.mock import patch

from PyQt6.QtWidgets import QDialog, QMessageBox

import cases_dialog
from launcher_fixture import ROCKSTAR_EXE, make_launcher_prefix
from nago_launcher import db, main_window, playtime, prefix_install, removal, saves_ui, stores
from nago_launcher.game_dialog import GameDialog
from nago_launcher.game_editor import general, sources

TITLE = "Red Dead Redemption 2"
WHEN = "2026-12-19 18:20:00"


class ImportTests(cases_dialog.DialogCase):
    add_dialog = cases_dialog.DialogTests.add_dialog

    def setUp(self):
        super().setUp()
        self.replace(general, "_is_steam_installed", return_value=True)
        self.pfx = make_launcher_prefix(self.root / "Launcher@2")
        self.con.execute("INSERT INTO games(name,game_type,exe_path,is_tool,prefix_path) "
                         "VALUES ('Rockstar Games Launcher','proton',?,1,?)",
                         (str(self.pfx / ROCKSTAR_EXE), str(self.pfx)))
        self.old = self.root / "Old"
        (self.old / "pfx/drive_c").mkdir(parents=True)
        self.con.execute("UPDATE games SET name=?,exe_path=?,prefix_path=?,playtime_minutes=762,"
                         "last_session_minutes=37,last_played=? WHERE id=1",
                         (TITLE, str(self.old / "RDR2.exe"), str(self.old), WHEN))
        self.con.commit()

    def pick(self, dialog=None, query="red dead", source="utility:2"):
        d = dialog or GameDialog(self.config)
        d._v2a_go("import")
        combo = d._v2a_src_combo
        combo.setCurrentIndex(combo.findData(source))
        d._v2a_search.setText(query)
        self.assertTrue(d._save_btn.isEnabled())
        return d

    def save(self, d):
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        self.add_dialog(d)
        return self.row()

    def test_removed_prefix_restart_and_rockstar_reimport(self):
        removal.remove_row(self.row())
        self.old.rename(self.root / "Trash")
        db.init_db()
        self.assertFalse(removal.history_rows())
        with patch.object(main_window.NAGOMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            row = self.save(self.pick())
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(self.pfx), 0))
        self.assertEqual((row["playtime_minutes"], row["last_session_minutes"], row["last_played"]),
                         (762, 37, WHEN))
        self.assertTrue(row["launcher_key"].startswith("rockstar:"))
        self.assertFalse(row["backup_key"])
        self.assertFalse(self.old.exists())
        removal.remove_row(row)
        with patch.object(main_window.NAGOMessageBox, "question", side_effect=AssertionError):
            again = self.save(self.pick())
        self.assertEqual(again["playtime_minutes"], 762)

    def test_conversion_and_utility_deletion_keep_original_game_stats(self):
        self.con.execute("UPDATE games SET is_tool=1,name='Utility' WHERE id=1")
        self.con.execute("DELETE FROM games WHERE id=1")
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT name,playtime_minutes FROM play_records").fetchall(),
                         [(TITLE, 762)])

    def test_history_move_reads_counters_from_database(self):
        stale = self.row()
        self.con.execute("UPDATE games SET playtime_minutes=810,last_session_minutes=48 WHERE id=1")
        self.con.commit()
        removal.history_add(stale, remove=True)
        prior = removal.history_rows()[0]
        self.assertEqual((prior["playtime_minutes"], prior["last_session_minutes"]), (810, 48))

    def test_failed_archive_blocks_removal(self):
        self.con.execute("CREATE TRIGGER fail_archive BEFORE INSERT ON play_records "
                         "BEGIN SELECT RAISE(ABORT, 'no space'); END")
        self.con.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            removal.remove_row(self.row())
        self.assertEqual(self.row()["playtime_minutes"], 762)

    def test_cross_store_requires_consent_and_preserves_steam_total(self):
        removal.remove_row(self.row())
        self.con.execute("INSERT INTO games(name,game_type,exe_path,playtime_minutes) "
                         "VALUES (?,'steam','1174180',900)", (TITLE,))
        self.con.commit()
        game = db.db_get_game(3)
        self.assertFalse(playtime.restore_record(self.con, 3, game, lambda *_: False))
        self.assertFalse(db.db_get_game(3)["last_played"])
        self.assertTrue(playtime.restore_record(self.con, 3, game, lambda *_: True))
        row = db.db_get_game(3)
        self.assertEqual((row["playtime_minutes"], row["last_played"]), (900, WHEN))

    def test_cross_store_history_transfers_only_stats(self):
        removal.history_add(self.row(), remove=True)
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES (?,'steam','1174180')", (TITLE,))
        self.con.commit()
        game = db.db_get_game(3)
        self.assertIsNone(removal.restore_from_history(self.con, 3, "steam", "1174180",
                                                      "1174180", TITLE, game, lambda *_: True))
        self.assertTrue(playtime.restore_record(self.con, 3, game, lambda prior, history: not history))
        self.assertEqual(len(removal.history_rows()), 1)
        self.assertFalse(db.db_get_game(3)["backup_key"])
        self.assertEqual(db.db_get_game(3)["playtime_minutes"], 762)

    def test_history_deletion_keeps_stats_and_rejects_conflicting_ids(self):
        self.con.execute("UPDATE games SET gog_id='123' WHERE id=1")
        self.con.commit()
        removal.history_add(self.row(), remove=True)
        self.con.execute("UPDATE history SET playtime_minutes=800")
        self.con.execute("DELETE FROM history")
        self.con.execute("INSERT INTO games(name,game_type,exe_path,gog_id) VALUES (?,'gog','RDR2.exe','456')",
                         (TITLE,))
        self.con.commit()
        game = db.db_get_game(3)
        self.assertFalse(playtime.restore_record(self.con, 3, game, lambda *_: True))
        self.con.execute("UPDATE games SET gog_id='123' WHERE id=3")
        self.con.commit()
        self.assertTrue(playtime.restore_record(self.con, 3, db.db_get_game(3)))
        self.assertEqual(db.db_get_game(3)["playtime_minutes"], 800)

    def test_reused_executable_cannot_silently_take_history(self):
        self.con.execute("UPDATE games SET name='Unrelated',ludusavi_title='Wrong' WHERE id=1")
        self.con.commit()
        game = self.row()
        removal.history_add(game, remove=True)
        self.assertIsNone(removal.restore_from_history(self.con, 2, "proton", "",
                                                       game["exe_path"], TITLE, {}))
        self.assertEqual(len(removal.history_rows()), 1)
        self.assertFalse(db.db_get_game(2)["backup_key"])

    def test_renamed_history_restores_custom_saves_to_flat_prefix(self):
        path = self.old / "pfx/drive_c/users/steamuser/save"
        path.mkdir(parents=True)
        (path / "game.dat").write_text("kept")
        self.con.execute("UPDATE games SET name='RDR2',use_ludusavi=0,auto_backup=1,"
                         "custom_save_paths=? WHERE id=1", (json.dumps([str(path)]),))
        self.con.commit()
        saves_ui.raw_backup(self.row(), [path])
        removal.history_add(self.row(), remove=True)
        self.old.rename(self.root / "Trash")
        with patch.object(main_window.NAGOMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes) as ask:
            row = self.save(self.pick())
            ask.assert_called_once()
        self.assertEqual((row["auto_backup"], row["playtime_minutes"]), (1, 762))
        paths = json.loads(row["custom_save_paths"])
        saves_ui.raw_restore(row, paths)
        self.assertEqual((self.pfx / "drive_c/users/steamuser/save/game.dat").read_text(), "kept")
        self.assertFalse((self.pfx / "pfx").exists())

    def test_history_flat_to_nested_and_invalid_auto_backup(self):
        target = self.root / "Nested"
        (target / "pfx/drive_c").mkdir(parents=True)
        self.con.execute("UPDATE games SET prefix_path=? WHERE id=1", (str(target),))
        removal.history_saves_to_game(self.con, dict(prefix_path=str(self.pfx), use_ludusavi=0,
            auto_backup=1, custom_save_paths=json.dumps([str(self.pfx / "drive_c/save")])), 1)
        row = db.db_get_game(1, con=self.con)
        self.assertEqual(json.loads(row["custom_save_paths"]), [str(target / "pfx/drive_c/save")])
        self.assertEqual(row["auto_backup"], 1)
        self.con.execute("UPDATE games SET custom_save_paths='',auto_backup=0 WHERE id=1")
        removal.history_saves_to_game(self.con, dict(auto_backup=1, ludusavi_title="Guess",
                                                     ludusavi_confirmed=0), 1)
        self.assertFalse(db.db_get_game(1, con=self.con)["auto_backup"])

    def test_search_cannot_save_hidden_selection(self):
        d = self.pick()
        self.assertEqual(d.name_input.toPlainText(), TITLE)
        d._v2a_search.setText("zzz no match")
        self.assertFalse(d._save_btn.isEnabled())
        with patch.object(main_window.NAGOMessageBox, "warning") as warn:
            d._save()
            warn.assert_called_once()
        d._v2a_search.clear()
        self.assertEqual(d.name_input.toPlainText(), TITLE)
        d._v2a_search.setText("far cry")
        self.assertTrue(self.save(d)["exe_path"].endswith("FarCry5.exe"))

    def test_stale_launcher_rejected_at_save_and_insert(self):
        d = self.pick()
        d._save()
        self.con.execute("UPDATE games SET prefix_path=? WHERE id=2", (str(self.root / "Moved"),))
        self.con.commit()
        with patch.object(main_window.NAGOMessageBox, "warning") as warn:
            d._save()
            warn.assert_called_once()
        with self.assertRaises(OSError):
            prefix_install.insert_entry(self.con, d.result_data, str(self.pfx))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM games").fetchone()[0], 2)

    def test_browse_then_import_and_galaxy_id(self):
        f = self.root / "Other" / "other.exe"
        f.parent.mkdir()
        f.touch()
        (f.parent / "goggame-123.info").write_text('{"gameId":"123","gameName":"Other"}')
        d = GameDialog(self.config)
        d._v2a_go("proton")
        with patch.object(sources.QFileDialog, "getOpenFileName", return_value=(str(f), "")):
            d._browse_exe()
        row = self.save(self.pick(d, "witcher"))
        self.assertTrue(row["exe_path"].endswith("witcher3.exe"))
        self.assertEqual(row["gog_id"], "1207664663")
        self.assertEqual(stores.resolve_gog_id(row), "1207664663")

    def test_non_gog_lutris_import(self):
        self.replace(general, "_is_lutris_installed", return_value=True)
        exe = self.root / "Lutris.exe"
        exe.touch()
        self.replace(sources, "find_gog_games_lutris", return_value=[
            dict(name="Test Lutris", exe_path=str(exe), platform="windows", source="Lutris")])
        row = self.save(self.pick(query="test lutris", source="lutris"))
        self.assertEqual((row["game_type"], row["umu_store"]), ("proton", "none"))

    def test_base_gog_metadata_beats_dlc(self):
        (self.root / "goggame-1.info").write_text('{"gameId":"1","rootGameId":"2","gameName":"DLC"}')
        (self.root / "goggame-2.info").write_text('{"gameId":"2","rootGameId":"2","gameName":"Base"}')
        self.assertEqual(stores.scan_install_dir_for_store(str(self.exe))["store_id"], "2")

    def test_search_across_stores_keeps_duplicate_titles_and_correct_prefix(self):
        self.replace(sources, "find_steam_games", return_value=[dict(name=TITLE, appid="1174180")])
        scan = self.replace(sources, "find_launcher_games", wraps=sources.find_launcher_games)
        d = GameDialog(self.config)
        d._v2a_go("import")
        self.assertEqual(d._v2a_source(), "steam")
        scan.assert_not_called()
        d._v2a_search.setText("red")
        d._v2a_search.setText("RED DEAD")
        matches = [d._v2a_list.item(i) for i in range(d._v2a_list.count())
                   if not d._v2a_list.item(i).isHidden()]
        self.assertEqual([it.text() for it in matches], [TITLE, TITLE])
        self.assertEqual(d._v2a_count.text(), "2 games to import")
        d._v2a_list.setCurrentItem(matches[1])
        self.app.processEvents()
        self.assertEqual(d._v2a_src_combo.currentData(), "utility:2")
        self.assertEqual(d._v2a_search.text(), "RED DEAD")
        self.assertEqual(d._utility_import()["utility_prefix"], str(self.pfx))
        d._v2a_list.setCurrentItem(matches[0])
        self.assertIsNone(d._utility_import())
        self.assertEqual(d._v2a_src_combo.currentData(), "steam")
        d._v2a_list.setCurrentItem(matches[1])
        d._v2a_search.clear()
        self.assertEqual(d._v2a_source(), "utility:2")
        self.assertEqual(d._v2a_count.text(), "5 games to import")
        scan.assert_called_once()
        row = self.save(d)
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(self.pfx), 0))
        self.assertTrue(row["exe_path"].endswith("RDR2.exe"))

    def test_search_switches_to_steam_without_writing_while_typing(self):
        d = self.pick()
        with patch.object(sources, "merge_save_config") as write:
            d._v2a_search.setText("demo")
            self.app.processEvents()
            self.assertEqual(d._v2a_source(), "steam")
            self.assertEqual(d.name_input.toPlainText(), "Demo")
            self.assertIsNone(d._utility_import())
            write.assert_not_called()
        d._save()
        self.assertEqual(d.result_data["exe_path"], "123")
        self.assertEqual(d.result_data["game_type"], "steam")
        self.assertFalse(d.result_data["_prefix_dropdown_choice"])

    def test_search_across_two_non_steam_sources_and_manual_switch(self):
        self.replace(general, "_is_lutris_installed", return_value=True)
        other = self.root / "other.exe"
        other.touch()
        self.replace(sources, "find_gog_games_lutris", return_value=[
            dict(name="Other", exe_path=str(other), platform="windows", source="Lutris")])
        d = self.pick()
        d._v2a_search.setText("other")
        self.assertEqual(d._v2a_src_combo.currentData(), "lutris")
        self.assertEqual(d.gog_combo.currentData()["exe_path"], str(other))
        self.assertIsNone(d._utility_import())
        combo = d._v2a_src_combo
        combo.setCurrentIndex(combo.findData("utility:2"))
        self.assertEqual(d._v2a_search.text(), "")
        self.assertEqual(d._v2a_count.text(), "5 games to import")
