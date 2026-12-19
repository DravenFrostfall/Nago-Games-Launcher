"""Ownership, History and Add Game recovery with real data and disposable prefixes."""
import sqlite3
from unittest.mock import Mock, patch

from nago_launcher import config, db, main_window, prefix, removal, saves, prefix_recovery as recovery
from profile_case import ProfileCase


class RecoveryTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.folder = self.root / "prefixes"
        self.folder.mkdir()
        config.merge_save_config({"prefixes_path": str(self.folder)})
        self.pin = self.folder / "Demo@1"
        self.add("Demo", self.pin, 1)
        self.old = self.wine("Demo@43")

    def add(self, name, pin, owner):
        self.con.execute("""INSERT INTO games(name,game_type,exe_path,prefix_path,prefix_owned)
                            VALUES (?,'proton',?,?,?)""", (name, name+".exe", str(pin), owner))
        self.con.commit()

    def wine(self, name):
        folder = self.folder / name
        (folder / "drive_c").mkdir(parents=True)
        (folder / "system.reg").touch()
        return folder

    def archive(self, path, owned=1, exe="Demo.exe"):
        self.con.execute("""INSERT INTO history(name,game_type,exe_path,prefix_path,prefix_owned,moved_at)
                            VALUES ('Demo','proton',?,?,?,datetime('now'))""", (str(exe), str(path), owned))
        self.con.commit()

    def recover(self):
        return main_window.MainWindow._recover_added_prefix(
            Mock(), self.con, 1, "Demo", "", [], "Demo.exe", "")

    def test_owner_returns_even_if_tool_still_borrows_prefix(self):
        self.archive(self.old)
        self.add("Tool", self.old / "pfx", 0)
        plan = removal.prefix_delete_plan(db.db_get_game(2))
        self.assertIn("History", plan["why"])
        result = removal.restore_from_history(self.con, 1, "proton", "", "Demo.exe", "Demo", {})
        self.assertEqual(result["restored_pin"], str(self.old))
        self.assertEqual(db.db_get_game(1)["prefix_owned"], 1)
        self.assertIn("Demo", removal.prefix_delete_plan(db.db_get_game(2))["owner"])

    def test_explicit_history_restore_preserves_offline_borrowed_pin(self):
        missing = self.root / "unmounted" / "old"
        self.archive(missing, 0)
        host = Mock()
        host.library_page._all_games = []
        host.library_page._game_cats = {}
        host.library_page._cards = {}
        self.con.execute("DELETE FROM games")
        self.con.commit()
        main_window.MainWindow._restore_from_history(host, 1)
        row = host.library_page._all_games[0]
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(missing), 0))
        self.assertTrue(prefix.prefix_location_error(missing))
        self.assertFalse(missing.exists())

    def test_live_owner_wins_over_stale_history_ownership(self):
        self.add("Owner", self.old, 1)
        alias = self.root / "alias"
        alias.symlink_to(self.old)
        h = dict(prefix_path=str(alias), prefix_owned=1)
        self.assertEqual(recovery.history_prefix(self.con, h, 1), (str(alias), 0))
        self.assertEqual(recovery.history_prefix(self.con, {}, 1, str(alias)), (str(alias), 0))

    def test_tool_reselecting_same_folder_keeps_ownership(self):
        game = db.db_get_game(1)
        self.assertEqual(recovery.tool_prefix(self.con, game, "Demo", str(self.pin / "pfx")), (str(self.pin), 1))
        self.assertEqual(recovery.tool_prefix(self.con, game, "Demo", str(self.old)), (str(self.old), 0))

    def test_installer_takes_priority_over_history(self):
        self.archive(self.old)
        removal.restore_from_history(self.con, 1, "proton", "", "Demo.exe", "Demo",
                                     {"tmp_prefix_path": "installed"})
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(self.pin))

    def test_ambiguous_history_fallback_leaves_both_rows(self):
        for parent in ("a", "b"):
            self.archive(self.old, exe=self.root / parent / "Demo.exe")
        self.assertIsNone(removal.restore_from_history(self.con, 1, "proton", "", "Demo.exe", "Demo", {}))
        self.assertEqual(len(removal.history_rows()), 2)

    def test_ignore_history_live_install_and_invalid_or_linked_candidates(self):
        self.archive(self.old)
        other = self.wine("Demo@11")
        self.add("Other", self.root / "external", 1)
        self.con.execute("UPDATE games SET install_dir=? WHERE id=2", (str(other / "drive_c"),))
        (self.folder / "Demo@12").mkdir()
        (self.folder / "Demo@13").symlink_to(self.wine("Other@99"))
        self.assertEqual(recovery.recovery_options(self.con, 1, "Demo", [("Demo",str(self.old))], ""), ([], set()))

    def test_multiple_candidates_require_explicit_choice(self):
        other = self.wine("Demo@34")
        with patch.object(main_window.QInputDialog, "getItem", return_value=("", False)) as picker:
            self.assertFalse(self.recover())
            self.assertIn(str(other), picker.call_args.args[3])
            self.assertIn(str(self.old), picker.call_args.args[3])
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(self.pin))
        with patch.object(main_window.QInputDialog, "getItem", return_value=(str(other), True)):
            self.recover()
        row = db.db_get_game(1)
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(other), 0))
        self.assertTrue(self.old.is_dir())

    def test_claim_during_prompt_blocks_reuse(self):
        with patch.object(main_window, "NAGOMessageBox") as prompt:
            prompt.return_value.exec.side_effect = lambda: self.add("Tool", self.old, 0) or True
            prompt.return_value.result_label.return_value = "Reuse"
            self.assertIn("changed", self.recover())
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(self.pin))

    def test_unavailable_claims_do_not_look_like_empty_library(self):
        self.con.execute("DROP TABLE history")
        with self.assertRaises(sqlite3.Error):
            recovery.recovery_options(self.con, 1, "Demo", [], "")

    def test_ambiguous_legacy_id_does_not_pin_or_launch_or_restore(self):
        self.wine("One@1")
        self.wine("Two@1")
        self.con.execute("UPDATE games SET prefix_path=''")
        self.con.commit()
        game = db.db_get_game(1)
        self.assertIn("Multiple", prefix.prepare_prefix_for_run(game)[1])
        self.assertIsNone(saves.save_prefix(game))
        self.assertIsNone(removal.prefix_delete_plan(game)["pfx"])
        self.assertFalse(db.db_get_game(1)["prefix_path"])

    def test_fresh_add_avoids_existing_folder_and_reserved_missing_pin(self):
        self.pin.mkdir()
        self.archive(self.folder / "Demo_2@1")
        fresh = recovery.fresh_prefix(self.con, "Demo", 1)
        self.assertEqual(fresh.name, "Demo_3@1")
        self.assertFalse(fresh.exists())

    def test_conflict_requires_explicit_trash_opt_in(self):
        self.wine("Demo@1")
        with (patch.object(main_window, "NAGOMessageBox") as prompt,
              patch.object(main_window, "_trash_or_delete_path") as trash):
            box = prompt.return_value
            box.result_label.return_value = "Use New"
            box.checkbox_checked.return_value = False
            args = (Mock(), self.con, 1, "Demo", str(self.pin), str(self.old), "Demo.exe", "", "test")
            main_window.MainWindow._settle_prefix_conflict(*args)
            trash.assert_not_called()
            box.checkbox_checked.return_value = True
            main_window.MainWindow._settle_prefix_conflict(*args)
            trash.assert_called_once_with(str(self.old))

    def test_use_old_remaps_installed_exe_and_keeps_new_folder(self):
        self.wine("Demo@1")
        for p in (self.pin, self.old):
            (p / "drive_c" / "Demo.exe").touch()
        self.con.execute("UPDATE games SET exe_path=?,install_dir=? WHERE id=1",
                         (str(self.pin / "drive_c/Demo.exe"), str(self.pin / "drive_c")))
        self.con.commit()
        with (patch.object(main_window, "NAGOMessageBox") as prompt,
              patch.object(main_window, "_trash_or_delete_path") as trash):
            prompt.return_value.result_label.return_value = "Use Old"
            prompt.return_value.checkbox_checked.return_value = False
            main_window.MainWindow._settle_prefix_conflict(
                Mock(), self.con, 1, "Demo", str(self.pin), str(self.old), "Demo.exe", "", "test")
            trash.assert_not_called()
        game = db.db_get_game(1)
        self.assertEqual(game["exe_path"], str(self.old / "drive_c/Demo.exe"))
        self.assertEqual(game["install_dir"], str(self.old / "drive_c"))
        self.assertEqual(game["prefix_owned"], 0)

    def test_external_archive_eligible_but_steam_managed_folder_excluded(self):
        external = self.wine("other").rename(self.root / "external")
        steam = self.wine("steamapps/compatdata/123/pfx")
        options, exact = recovery.recovery_options(
            self.con, 1, "Renamed", [("Renamed", str(p)) for p in (external, steam)], "")
        self.assertEqual(options, [str(external)])
        self.assertEqual(exact, {str(external)})

    def test_use_old_rechecks_executable_before_trashing_new(self):
        self.wine("Demo@1")
        exe = self.pin / "drive_c/Demo.exe"
        old_exe = self.old / "drive_c/Demo.exe"
        exe.touch()
        old_exe.touch()
        self.con.execute("UPDATE games SET exe_path=? WHERE id=1", (str(exe),))
        self.con.commit()

        def during_prompt():
            old_exe.rename(old_exe.with_suffix(".bak"))
            return True

        with (patch.object(main_window, "NAGOMessageBox") as prompt,
              patch.object(main_window, "_trash_or_delete_path") as trash):
            prompt.return_value.exec.side_effect = during_prompt
            prompt.return_value.result_label.return_value = "Use Old"
            prompt.return_value.checkbox_checked.return_value = True
            main_window.MainWindow._settle_prefix_conflict(
                Mock(), self.con, 1, "Demo", str(self.pin), str(self.old), "Demo.exe", "", "test")
            trash.assert_not_called()
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(self.pin))
        self.assertEqual(db.db_get_game(1)["exe_path"], str(exe))
