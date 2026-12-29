"""Reproduce the data-loss audit in a disposable profile only."""
from datetime import datetime
import json
import os
import shutil
import sqlite3
from unittest.mock import patch

from PyQt6.QtTest import QTest

from nago_launcher import backup_engine as engine, config as profile, db, library_page, main_window
from nago_launcher import prefix, removal, save_safety, saves_ui
from profile_case import DesktopCase


class RemovalSafety(DesktopCase):
    def setUp(self):
        super().setUp()
        self.con = self.connect()
        self.pfx = self.root / "Demo@1"
        self.pfx.mkdir()
        (self.pfx / "drive_c").mkdir()
        (self.pfx / "system.reg").touch()
        self.save = self.pfx / "drive_c" / "only.save"
        self.save.write_bytes(b"only copy")
        self.con.execute("INSERT INTO games(name,game_type,exe_path,prefix_path) "
                         "VALUES ('Demo','proton','demo.exe',?)", (str(self.pfx),))
        self.con.commit()
        self.page = library_page.LibraryPage(profile.load_config())
        self.game = self.page._entry_row(1)
        self.wipe = self.replace(self.page, "_wipe_in_background")
        self.box = self.replace(library_page, "NAGOMessageBox")

    def test_delete_prefix_rejects_personal_and_unverified_folders(self):
        self.box.return_value.result_label.return_value = "Delete"
        trash = self.replace(library_page, "_trash_or_delete_path")
        docs = self.root / "Documents"
        docs.mkdir()
        self.page._delete_prefix(dict(self.game, prefix_path=str(docs)))
        trash.assert_not_called()
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertIsNone(removal._prefix_wipe_target(dict(self.game, prefix_path=str(docs))))

    def test_delete_prefix_shared_with_a_borrower_asks_then_trashes(self):
        self.con.execute("UPDATE games SET prefix_owned=1")
        self.con.execute("INSERT INTO games(name,game_type,exe_path,is_tool,prefix_path,prefix_owned) "
                         "VALUES ('Rockstar Launcher','proton',?,1,?,0)",
                         (str(self.pfx / "drive_c" / "Launcher.exe"), str(self.pfx)))
        self.con.commit()
        game = self.page._entry_row(1)
        self.box.return_value.result_label.return_value = "Delete"
        trash = self.replace(library_page, "_trash_or_delete_path", return_value="gio")
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.page._delete_prefix(game)
        asked = self.box.call_args_list[-1].args[2]
        self.assertIn("Rockstar Launcher", asked)
        trash.assert_called_once_with(self.pfx, exclude_id=1, confirmed={2: "Rockstar Launcher"})
        # Cancelled: nothing goes.
        trash.reset_mock()
        self.box.return_value.result_label.return_value = "Cancel"
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.page._delete_prefix(game)
        trash.assert_not_called()

    def test_trash_refused_prefix_asks_then_deletes_permanently(self):
        # Kept prefixes became orphans: when only the Trash says no, ask.
        self.con.execute("UPDATE games SET prefix_owned=1")
        self.con.commit()
        game = self.page._entry_row(1)
        self.replace(library_page, "_trash_or_delete_path", return_value="failed")
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.box.return_value.result_label.side_effect = ["Delete", "Keep"]
            self.page._delete_prefix(game)
            self.assertEqual(self.box.call_args_list[-1].args[1], "Trash Unavailable")
            self.assertTrue(self.pfx.exists())          # Keep keeps it
            self.box.return_value.result_label.side_effect = ["Delete", "Delete Permanently"]
            self.page._delete_prefix(game)
        self.assertFalse(self.pfx.exists())

    def test_remove_collects_trash_refusals_for_a_permanent_delete(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(removal, "_trash_or_delete_path", return_value="failed")
        game = dict(self.game, prefix_owned=1)
        ids = {str(self.pfx): removal._identity(self.pfx)}
        removal.remove_row(game)
        no_trash = []
        self.assertEqual(removal._wipe_paths([self.pfx], game, ids, no_trash=no_trash), [self.pfx])
        self.assertEqual(no_trash, [self.pfx])
        self.assertTrue(self.pfx.exists())
        self.assertEqual(removal._wipe_paths([self.pfx], game, ids, permanent=True), [])
        self.assertFalse(self.pfx.exists())

    def test_permanent_delete_clears_write_protected_folders(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        locked = self.pfx / "drive_c" / "Locked"
        locked.mkdir()
        (locked / "file").write_text("x")
        locked.chmod(0o500)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o700))
        self.assertTrue(removal._rmtree_checked(self.pfx))
        self.assertFalse(self.pfx.exists())

    def test_prefix_becomes_busy_while_confirmation_is_open(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(prefix.shutil, "which", return_value="gio")
        trash = self.replace(prefix.subprocess, "run")
        self.box.return_value.result_label.return_value = "Delete"
        self.replace(prefix, "iter_wine_prefixes", side_effect=[iter(()), iter([(None, str(self.pfx))])])
        self.page._delete_prefix(self.game)
        self.assertEqual(self.box.call_args_list[0].args[1], "Delete Prefix")
        self.assertEqual(self.box.call_args_list[-1].args[1], "Delete Failed")
        trash.assert_not_called()
        self.assertTrue(self.save.exists())

    def test_busy_prefix_warning_does_not_offer_to_kill_unmatched_processes(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(prefix, "iter_wine_prefixes", return_value=iter([(None, str(self.pfx))]))
        trash = self.replace(library_page, "_trash_or_delete_path")
        self.page._delete_prefix(self.game)
        self.assertEqual(self.box.call_args.args[1], "Prefix In Use")
        self.assertNotIn("Kill Prefix Processes", self.box.call_args.args[2])
        trash.assert_not_called()

    def test_no_trash_never_means_hard_delete(self):
        with patch.object(removal, "_unsafe_delete_target", return_value=""), \
             patch.object(prefix.shutil, "which", return_value=None):
            self.assertTrue(removal._safe_prefix_folder(self.pfx, 1))
            self.assertEqual(prefix._trash_or_delete_path(self.pfx, exclude_id=1), "failed")
        self.assertEqual(self.save.read_bytes(), b"only copy")

    def test_use_old_failed_commit_preserves_new_install(self):
        old = self.root / "old"
        (old / "drive_c").mkdir(parents=True)
        (old / "system.reg").touch()
        dialog = self.replace(main_window, "NAGOMessageBox")
        dialog.return_value.result_label.return_value = "Use Old"
        trash = self.replace(main_window, "_trash_or_delete_path")
        self.con.execute("CREATE TRIGGER stop BEFORE UPDATE ON games "
                         "BEGIN SELECT RAISE(ABORT,'write failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            main_window.MainWindow._settle_prefix_conflict(
                self.page, self.con, 1, "Demo", str(self.pfx), str(old), "", "", "test")
        trash.assert_not_called()
        self.assertTrue(self.save.exists())

    def test_missing_engine_keeps_prefix_and_history_location(self):
        self.box.return_value.result_label.return_value = "Move"
        self.replace(engine, "available", return_value=False)
        self.page._move_to_history(1)
        self.assertIsNone(self.page._entry_row(1))
        self.assertEqual(removal.history_rows()[0]["prefix_path"], str(self.pfx))
        self.wipe.assert_not_called()
        self.assertTrue(self.save.exists())

    def test_partial_engine_result_is_failure(self):
        self.replace(engine, "available", return_value=True)
        self.replace(library_page, "run_job", side_effect=lambda fn, on_done, **kw:
                     on_done(dict(fileCount=1, anyFailed=True)))
        results = []
        self.page._history_backup(self.game, results.append)
        self.assertEqual(results, ["failed"])

    def test_failed_delete_rolls_back_history_and_stops_cleanup(self):
        self.con.execute("CREATE TRIGGER stop BEFORE DELETE ON games "
                         "BEGIN SELECT RAISE(ABORT,'locked'); END")
        cleanup = self.replace(library_page, "_wipe_entry_data")
        self.box.return_value.result_label.return_value = "Move"
        self.page._move_to_history(1)
        self.assertEqual(removal.history_rows(), [])
        dlg = self.replace(library_page, "RemoveEntryDialog")
        dlg.return_value.choice.return_value = {"prefix": [self.pfx]}
        self.page._delete_game(1)
        self.assertIsNotNone(self.page._entry_row(1))
        cleanup.assert_not_called()
        self.wipe.assert_not_called()
        self.assertEqual(self.con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertFalse(self.con.execute("PRAGMA foreign_key_check").fetchall())

    def test_ownership_read_failure_blocks_deletion(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(removal, "db_con", side_effect=sqlite3.OperationalError("locked"))
        self.assertIsNone(removal._prefix_wipe_target(self.game))
        install = self.root / "install"
        install.mkdir()
        game = dict(self.game, install_dir=str(install), exe_path=str(install / "demo.exe"))
        self.assertIsNone(removal._install_delete_target(game)[0])

    def test_remove_dialog_shows_a_refused_prefix_with_its_reason(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        own = removal.RemoveEntryDialog(dict(self.game, prefix_owned=1), False)
        self.assertTrue(own.sw["prefix"].isEnabled())
        borrowed = removal.RemoveEntryDialog(dict(self.game, prefix_owned=0), False)
        sw = borrowed.sw["prefix"]
        self.assertFalse(sw.isEnabled())
        self.assertFalse(sw.isChecked())
        self.assertEqual(sw._desc, "Refused: borrowed from another entry")
        self.assertIn("didn't create", sw.toolTip())
        self.assertEqual(borrowed.choice().get("prefix", []), [])

    def test_install_inside_the_prefix_goes_with_it(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(removal, "_can_trash", return_value=True)
        tool = self.pfx / "drive_c" / "Tool"
        tool.mkdir()
        game = dict(self.game, prefix_owned=1, install_dir=str(tool),
                    exe_path=str(tool / "tool.exe"))
        d = removal.RemoveEntryDialog(game, True)
        pfx, inst = d.sw["prefix"], d.sw["install"]
        self.assertTrue(inst.isEnabled())
        pfx.setChecked(True)
        self.assertFalse(inst.isEnabled())
        self.assertTrue(inst.isChecked())
        self.assertTrue(inst._desc.startswith("Goes with the Wine prefix"))
        self.assertNotIn("install", d.choice())     # the prefix covers it
        pfx.setChecked(False)
        self.assertTrue(inst.isEnabled())
        self.assertFalse(inst.isChecked())

    def test_install_deletion_cannot_bypass_prefix_protection(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        game = dict(self.game, install_dir=str(self.pfx), exe_path=str(self.save))
        self.assertIsNone(removal._install_delete_target(game, [])[0])

    def test_pending_wipes_are_quarantined(self):
        paths = [str(self.pfx)]
        profile.merge_save_config({"pending_wipes": paths})
        db.init_db()
        self.assertEqual(profile.load_config()["quarantined_wipes"], paths)
        self.assertFalse(profile.load_config()["pending_wipes"])
        self.assertEqual(removal._wipe_paths(paths), paths)
        self.assertTrue(self.save.exists())

    def test_reclaimed_replaced_and_linked_folders_are_kept(self):
        self.replace(removal, "_unsafe_delete_target", return_value="")
        delete = self.replace(removal, "_trash_or_delete_path", return_value="gio")
        ids = {str(self.pfx): removal._identity(self.pfx)}
        removal.remove_row(self.game)
        def wipe():
            return removal._wipe_paths([self.pfx], self.game, ids)
        self.assertEqual(wipe(), [])
        delete.assert_called_once()
        delete.reset_mock()
        self.con.execute("INSERT INTO games(name,exe_path,prefix_path) VALUES ('Other','x',?)",
                         (str(self.pfx),))
        self.con.commit()
        self.assertEqual(wipe(), [self.pfx])
        self.con.execute("DELETE FROM games")
        self.con.commit()
        moved = self.root / "moved"
        self.pfx.rename(moved)
        self.pfx.mkdir()
        self.assertEqual(wipe(), [self.pfx])
        self.pfx.rmdir()
        self.pfx.symlink_to(moved)
        self.assertEqual(wipe(), [self.pfx])
        delete.assert_not_called()

    def test_history_remaps_only_known_prefix_paths(self):
        new = self.root / "new"
        external = str(self.root / "Demo@11" / "save")
        paths = json.dumps([str(self.save), external])
        self.con.execute("UPDATE games SET prefix_path=?", (str(new),))
        removal.history_saves_to_game(self.con, dict(prefix_path=str(self.pfx),
                                                     custom_save_paths=paths), 1)
        saved = self.con.execute("SELECT custom_save_paths FROM games").fetchone()[0]
        self.assertEqual(json.loads(saved), [str(new / "drive_c" / "only.save"), external])

    def test_upgrade_archives_legacy_records_once(self):
        self.con.execute("INSERT INTO playtime_archive(exe_filename,game_name,game_type,"
                         "archived_at,playtime_minutes) VALUES ('old','Old','native','2020',500)")
        self.con.commit()
        db.init_db()
        db.init_db()
        self.assertEqual(self.con.execute("SELECT game_name, playtime_minutes "
                                          "FROM legacy_playtime_archive").fetchall(), [("Old", 500)])
        self.assertEqual(removal.history_rows(), [])


class SaveSafety(DesktopCase):
    def setUp(self):
        super().setUp()
        self.replace(engine, "GAME_BACKUPS", self.root / "games")
        self.replace(saves_ui, "NAGO_MANUAL_BACKUPS", self.root / "legacy")
        self.game = dict(id=1, name="Demo")
        self.a, self.b = self.root / "a", self.root / "b"
        self.a.write_bytes(b"first")
        self.b.write_bytes(b"second")

    def test_identity_survives_title_collisions_and_readd(self):
        for gid, name in enumerate(("Demo", "Demo", "Demo.", "Demo.old", "Demo.staging"), 1):
            self.a.write_text(str(gid))
            saves_ui.raw_backup(dict(id=gid, name=name), [self.a])
        saves_ui.raw_restore(dict(id=99, name="Renamed", backup_key="1"), [self.a])
        self.assertEqual(self.a.read_text(), "1")
        self.assertIs(engine._lock_for(self.game), engine._lock_for(dict(id=99, backup_key="1")))

    def test_missing_source_preserves_complete_snapshot_and_rotation(self):
        saves_ui.raw_backup(self.game, [self.a, self.b])
        self.b.unlink()
        self.a.write_text("changed")
        result = saves_ui.raw_backup(self.game, [self.a, self.b])
        self.assertEqual((result["fileCount"], result["missing"]), (1, 1))
        self.assertEqual(result["skipped"], [(self.b, "not there")])
        self.assertEqual((saves_ui.raw_source(self.game) / "a").read_text(), "changed")
        older = saves_ui.raw_versions(self.game)[1]
        self.assertEqual((saves_ui._version_path(older) / "b").read_text(), "second")

    def test_interrupted_manual_restore_rolls_back(self):
        saves_ui.raw_backup(self.game, [self.a, self.b])
        self.a.write_text("live")
        self.b.write_text("newer")
        copy = save_safety.atomic_copy
        def fail_second(src, dst):
            if src.name == "b":
                raise OSError("disk full")
            copy(src, dst)
        with patch.object(save_safety, "atomic_copy", fail_second), self.assertRaises(OSError):
            saves_ui.raw_restore(self.game, [self.a, self.b])
        self.assertEqual([self.a.read_text(), self.b.read_text()], ["live", "newer"])

    def test_redirected_same_file_requires_new_confirmation_on_change(self):
        dst = self.root / "current" / "drive_c" / "save"
        dst.parent.mkdir(parents=True)
        dst.write_text("newer")
        game = dict(self.game, game_type="proton", prefix_path=str(dst.parent.parent))
        data = {"games": {"Demo": {"files": {"/old/drive_c/save": {"change": "Same"}}}}}
        with patch.object(engine, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.return_value = data
            plan = engine.restore_plan(game, "Demo")
            self.assertEqual(plan["overwrite"], 1)
            dst.write_text("changed")
            with self.assertRaises(engine.EngineError):
                engine.restore(game, "Demo", approved=plan)
            self.assertTrue(all("--preview" in c.args[0] for c in api.run.call_args_list))

    def test_failed_ludusavi_restore_recovers_live_file(self):
        data = {"games": {"Demo": {"files": {str(self.a): {}}}}}
        def run(args, **kw):
            if args[0] == "restore" and "--force" in args:
                self.a.write_text("partial")
                return dict(data, errors={"someGamesFailed": True})
            return data
        with patch.object(engine, "_Session") as session:
            session.return_value.__enter__.return_value.run.side_effect = run
            plan = engine.restore_plan(self.game, "Demo")
            with self.assertRaises(engine.EngineError):
                engine.restore(self.game, "Demo", approved=plan)
        self.assertEqual(self.a.read_text(), "first")

    def test_ludusavi_restore_backs_up_what_it_replaces_or_stops(self):
        def restore(backup, version=None, preview=None):
            calls = []
            def run(args, **kw):
                calls.append(args)
                if args[0] == "restore":
                    return {"games": {"Demo": {"files": {str(self.a): {}}}}}
                return (preview or {}) if "--preview" in args else backup
            with patch.object(engine, "_Session") as session:
                session.return_value.__enter__.return_value.run.side_effect = run
                plan = engine.restore_plan(self.game, "Demo", version)
                try:
                    engine.restore(self.game, "Demo", version, approved=plan)
                finally:
                    self.sessions = session.call_args_list
            return [a for a in calls if "--force" in a]
        root = engine.backup_root(self.game, "before")
        held = {"games": {"Demo": {"files": {str(self.a): {"change": "Different"}}}}}
        backup, restored = restore(held)
        self.assertEqual((backup[0], backup[backup.index("--path") + 1], restored[0]),
                         ("backup", str(root), "restore"))
        self.assertEqual(backup[backup.index("--full-limit") + 1], "10")
        # The files themselves are named, whatever the title covers by now.
        self.assertIn([str(self.a)], [c.kwargs.get("files") for c in self.sessions])
        # One of these copies being restored isn't dropped to make room.
        backup, _ = restore(held, dict(root=str(root), name=".", title="Demo"))
        self.assertEqual(backup[backup.index("--full-limit") + 1], "100")
        # Already in the newest backup of a kind: no second copy.
        same = {"games": {"Demo": {"files": {str(self.a): {"change": "Same"}}}}}
        self.assertEqual([c[0] for c in restore(held, preview=same)], ["restore"])
        for bad in ({}, dict(held, errors={"someGamesFailed": True}),
                    {"games": {"Demo": {"files": {str(self.a): {"failed": True}}}}}):
            with self.assertRaisesRegex(engine.EngineError, "Nothing was restored"):
                restore(bad)
        self.a.unlink()                     # nothing to lose
        self.assertEqual([c[0] for c in restore({})], ["restore"])

    def test_legacy_snapshot_requires_confirmation_and_survives_new_backup(self):
        old = saves_ui.NAGO_MANUAL_BACKUPS / "Demo"
        old.mkdir(parents=True)
        (old / "a").write_text("legacy")
        with self.assertRaises(ValueError):
            saves_ui.raw_restore(self.game, [self.a])
        approval = saves_ui.raw_approval(old, [self.a])
        saves_ui.raw_restore(self.game, [self.a], approval)
        self.assertEqual(self.a.read_text(), "legacy")
        self.a.write_text("recent")
        saves_ui.raw_backup(self.game, [self.a])
        self.assertEqual((old / "a").read_text(), "legacy")
        found = saves_ui.raw_versions(self.game)
        self.assertEqual([v["name"] for v in found if v.get("read_only")], ["Demo"])
        self.assertNotEqual(saves_ui.raw_source(self.game), old)
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        self.replace(saves_ui.NAGOMessageBox, "confirm_delete", return_value=True)
        trash = self.replace(saves_ui, "_trash_only", side_effect=lambda p: shutil.rmtree(p) or "")
        picker = saves_ui.RawBackupPicker(None, self.game, found)
        self.addCleanup(picker.deleteLater)
        picker._on_delete_all()             # everything but the old copy
        self.assertEqual(trash.call_count, len(found) - 1)
        self.assertEqual([v["name"] for v in saves_ui.raw_versions(self.game)], ["Demo"])

    def test_raw_restore_refuses_snapshot_swapped_after_preview(self):
        saves_ui.raw_backup(self.game, [self.a])
        approved = saves_ui.raw_approval(saves_ui.raw_source(self.game), [self.a])
        self.a.write_text("changed")
        saves_ui.raw_backup(self.game, [self.a])
        with self.assertRaises(ValueError):
            saves_ui.raw_restore(self.game, [self.a], approved)

    def test_version_picker_previews_selected_snapshot_before_force(self):
        from nago_launcher import game_dialog
        from nago_launcher.game_editor import backups
        from PyQt6.QtWidgets import QDialog, QMessageBox
        from unittest.mock import Mock
        ui = Mock()
        ui.game = self.game
        ui._restore_blocked_by_running.return_value = False
        versions = [dict(name=n, root="/fixture", kind="manual", legacy=False)
                    for n in ("newest", "older")]
        picker = self.replace(backups, "RestoreVersionPickerDialog").return_value
        picker.exec.return_value = QDialog.DialogCode.Accepted
        picker.chosen.return_value = ("/fixture", "older", "Demo")
        picker.deleted_any = False
        jobs = self.replace(backups, "run_job")
        self.replace(game_dialog.NAGOMessageBox, "question", return_value=QMessageBox.StandardButton.No)
        game_dialog.GameDialog._bk_show_versions(ui, "Demo", versions, -1)
        self.assertEqual(jobs.call_args.args, (engine.restore_plan, self.game, "Demo", versions[1]))
        jobs.call_args.kwargs["on_done"]({"files": [str(self.a)], "overwrite": 1})
        jobs.assert_called_once()

    def show_custom_backups(self, act):
        """Edit Game with Custom paths, Show backups clicked. act(picker)
        stands in for the user; its result is what the window returns."""
        from nago_launcher.game_dialog import GameDialog
        self.game = dict(self.game, game_type="native", exe_path="/g",
                         custom_save_paths=json.dumps([str(self.a)]))
        dialog = GameDialog({}, self.game)
        self.addCleanup(dialog.deleteLater)
        dialog._bk_use_ludusavi_cb.setChecked(False)
        with patch.object(saves_ui.RawBackupPicker, "exec", act):
            dialog._bk_restore_btn.click()
        return dialog

    def test_show_backups_lists_custom_paths_backups_before_anything_else(self):
        from nago_launcher.game_editor import backups
        saves_ui.raw_backup(self.game, [self.a])
        self.a.write_text("second")
        saves_ui.raw_backup(self.game, [self.a])
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        ask = self.replace(backups.NAGOMessageBox, "question")
        rows = []
        def look(picker):
            rows.extend((saves_ui._version_path(v) / "a").read_text() for v in picker._versions)
            return 0                       # Close
        self.show_custom_backups(look)
        self.assertEqual(rows, ["second", "first"])
        ask.assert_not_called()

    def test_older_custom_backup_can_be_restored(self):
        from PyQt6.QtWidgets import QMessageBox
        from nago_launcher.game_editor import backups
        saves_ui.raw_backup(self.game, [self.a])
        self.a.write_text("second")
        saves_ui.raw_backup(self.game, [self.a])
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        ask = self.replace(backups.NAGOMessageBox, "question",
                           return_value=QMessageBox.StandardButton.Yes)
        def pick(picker):
            picker._list.setCurrentRow(1)
            return 1                       # Restore
        dialog = self.show_custom_backups(pick)
        for _ in range(100):
            if self.a.read_text() == "first":
                break
            QTest.qWait(20)
        QTest.qWait(50)
        self.assertEqual(self.a.read_text(), "first")
        ask.assert_called_once()
        self.assertTrue(dialog._bk_restore_btn.isEnabled())

    def test_deleting_custom_backups_goes_to_the_trash_and_nowhere_else(self):
        saves_ui.raw_backup(self.game, [self.a])
        self.a.write_text("second")
        saves_ui.raw_backup(self.game, [self.a])
        trash = self.replace(saves_ui, "_trash_only",
                             side_effect=lambda p: shutil.rmtree(p) or "")
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        self.replace(saves_ui.NAGOMessageBox, "confirm_delete", return_value=True)
        root = saves_ui.raw_root(self.game)
        newest, older = saves_ui.raw_versions(self.game)
        picker = saves_ui.RawBackupPicker(None, self.game, [newest, older])
        self.addCleanup(picker.deleteLater)
        picker._on_delete()
        self.assertEqual([c.args[0] for c in trash.call_args_list], [saves_ui._version_path(newest)])
        self.assertEqual(saves_ui.raw_versions(self.game), [older])
        picker._on_delete_all()
        self.assertEqual(saves_ui.raw_versions(self.game), [])
        self.assertEqual(list(root.iterdir()), [])      # no empty game folder left
        self.assertTrue(saves_ui.raw_delete(self.game, [self.root]))
        self.assertTrue(self.a.is_file())

    def test_custom_backups_sit_under_the_game_name_with_their_date(self):
        game = dict(self.game, name="Fallout: New Vegas")
        saves_ui.raw_backup(game, [self.a])
        self.a.write_text("played")
        saves_ui.raw_backup(game, [self.a], "auto")
        folder = self.root / "games" / "1" / "custom" / "Fallout_ New Vegas"
        names = sorted(p.name for p in folder.iterdir())
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertRegex(name, r"^\d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d")
        self.assertEqual(sorted(v["kind"] for v in saves_ui.raw_versions(game)), ["auto", "manual"])
        self.assertEqual(saves_ui.raw_name(dict(name="..")), "Game")
        self.assertEqual(saves_ui.raw_name(dict(name=".hack")), "hack")

    def test_unchanged_saves_are_not_backed_up_twice(self):
        folder = self.root / "saves"
        folder.mkdir()
        (folder / "slot1").write_text("one")
        first = saves_ui.raw_backup(self.game, [folder])
        again = saves_ui.raw_backup(self.game, [folder], "auto")
        self.assertTrue(again["unchanged"])
        self.assertEqual(again["dest"], first["dest"])
        (folder / "slot1").write_text("two")        # same size, different save
        self.assertNotIn("unchanged", saves_ui.raw_backup(self.game, [folder]))
        (folder / "slot2").write_text("one")
        self.assertNotIn("unchanged", saves_ui.raw_backup(self.game, [folder]))
        (folder / "slot2").unlink()                 # back to an earlier state
        self.assertTrue(saves_ui.raw_backup(self.game, [folder])["unchanged"])
        self.assertEqual(len(saves_ui.raw_versions(self.game)), 3)

    def test_old_current_and_previous_move_to_dated_folders(self):
        old = self.root / "games" / "1" / "raw"
        for name, day in (("current", 25), ("previous", 24)):
            (old / name).mkdir(parents=True)
            (old / name / "a").write_text(name)
            when = datetime(2026, 12, day, 6, 39).timestamp()
            os.utime(old / name, (when, when))
        found = saves_ui.raw_versions(self.game)
        self.assertEqual([(v["name"], (saves_ui._version_path(v) / "a").read_text()) for v in found],
                         [("2026-12-25 06.39.00", "current"), ("2026-12-24 06.39.00", "previous")])
        self.assertFalse(old.exists())
        self.assertEqual(saves_ui.raw_versions(self.game), found)

    def test_only_the_oldest_custom_backups_are_dropped(self):
        self.replace(saves_ui, "_RAW_LIMIT", 2)
        for text in ("one", "two", "three"):
            self.a.write_text(text)
            saves_ui.raw_backup(self.game, [self.a])
        self.a.write_text("exit")
        saves_ui.raw_backup(self.game, [self.a], "auto")
        kept = {(saves_ui._version_path(v) / "a").read_text() for v in saves_ui.raw_versions(self.game)}
        self.assertEqual(kept, {"two", "three", "exit"})

    def test_backup_on_exit_with_custom_paths_counts_as_on_exit(self):
        from nago_launcher.lifecycle import LaunchController
        con = self.connect()
        con.execute("INSERT INTO games(id,name,exe_path,game_type,use_ludusavi,auto_backup,"
                    "custom_save_paths) VALUES (1,'Demo','/g','native',0,1,?)",
                    (json.dumps([str(self.a)]),))
        con.commit()
        for expected in (1, 1):                     # the second exit has nothing new
            pills = []
            host = LaunchController({})
            host.backup_changed.connect(lambda _gid, state: pills.append(state))
            host._auto_backup_game(1)
            for _ in range(100):
                if pills[-1] != "running":
                    break
                QTest.qWait(20)
            QTest.qWait(50)
            self.assertEqual(pills, ["running", "success"])
            found = saves_ui.raw_versions(self.game)
            self.assertEqual([v["kind"] for v in found], ["auto"] * expected)
        row = db.db_get_game(1)
        self.assertTrue(row["last_auto_backup"])
        self.assertFalse(row["last_backup"])

    def test_exit_pill_with_custom_paths_that_have_no_files(self):
        from nago_launcher.lifecycle import LaunchController
        con = self.connect()
        con.execute("INSERT INTO games(id,name,exe_path,game_type,use_ludusavi,auto_backup) "
                    "VALUES (1,'Demo','/g','native',0,1)")
        for paths, expected in (([self.root / "none"], "nosaves"),
                                ([self.a, self.root / "none"], "partial")):
            con.execute("UPDATE games SET custom_save_paths=?", (json.dumps(list(map(str, paths))),))
            con.commit()
            pills = []
            host = LaunchController({})
            host.backup_changed.connect(lambda _gid, state: pills.append(state))
            host._auto_backup_game(1)
            QTest.qWait(200)
            self.assertEqual(pills, ["running", expected])
        self.assertEqual(len(saves_ui.raw_versions(self.game)), 1)

    def test_path_added_later_does_not_block_older_backups(self):
        saves_ui.raw_backup(self.game, [self.a])
        old = saves_ui.raw_source(self.game)
        self.a.write_text("newer")
        self.assertFalse(saves_ui.raw_plan(old, [self.a, self.b])["same"])
        self.assertEqual(saves_ui.raw_restore(self.game, [self.a, self.b])["restored"], 1)
        self.assertEqual((self.a.read_text(), self.b.read_text()), ("first", "second"))
        with self.assertRaisesRegex(ValueError, "none of the current"):
            saves_ui.raw_restore(self.game, [self.b])

    def test_replaced_saves_are_backed_up_before_a_restore(self):
        self.replace(saves_ui, "_RAW_LIMIT_BEFORE", 2)
        saves_ui.raw_backup(self.game, [self.a])
        first = saves_ui.raw_source(self.game)
        for text in ("one", "two", "three"):
            self.a.write_text(text)
            saves_ui.raw_restore(self.game, [self.a], source=first)
            self.assertEqual(self.a.read_text(), "first")
        before = [v for v in saves_ui.raw_versions(self.game) if v["kind"] == "before"]
        self.assertEqual([(saves_ui._version_path(v) / "a").read_text() for v in before],
                         ["three", "two"])
        # Going back to the oldest must not drop it to make room.
        self.a.write_text("four")
        saves_ui.raw_restore(self.game, [self.a], source=saves_ui._version_path(before[1]))
        self.assertEqual(self.a.read_text(), "two")
        self.a.write_text("five")
        with patch.object(saves_ui.shutil, "copy2", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "Nothing was restored(.|\n)*disk full"):
                saves_ui.raw_restore(self.game, [self.a], source=first)
        self.assertEqual(self.a.read_text(), "five")

    def test_restore_follows_the_recorded_place_when_save_paths_change(self):
        saved = self.root / "game" / "Saved"
        (saved / "deep").mkdir(parents=True)
        (saved / "deep" / "slot").write_text("one")
        (saved / "ini").write_text("one")
        saves_ui.raw_backup(self.game, [saved, self.a])
        source = saves_ui.raw_source(self.game)
        def restore(paths):
            (saved / "deep" / "slot").write_text("two")
            (saved / "ini").write_text("two")
            plan = saves_ui.raw_plan(source, paths)
            saves_ui.raw_restore(self.game, paths, source=source)
            return ((saved / "deep" / "slot").read_text(), (saved / "ini").read_text(), plan["skipped"])
        self.assertEqual(restore([saved.parent, self.a]), ("one", "one", []))
        self.assertEqual(restore([saved / "deep", self.a]),
                         ("one", "two", [f"{saved} (the rest of it)"]))
        self.assertEqual(restore([saved]), ("one", "one", [str(self.a)]))
        # Another folder with the same name: it goes there, but the plan says so.
        other = self.root / "other" / "Saved"
        other.mkdir(parents=True)
        (other / "new").write_text("x")
        plan = saves_ui.raw_plan(source, [other])
        self.assertEqual([(p["path"], p["was"]) for p in plan["places"]], [(other, saved)])
        self.assertEqual(plan["extra"], [other / "new"])

    def test_same_windows_path_in_a_new_prefix_is_the_same_place(self):
        old, new = (self.root / p / "drive_c/users/steamuser/Saved Games/X" for p in ("p1", "p2/pfx"))
        for folder, text in ((old, "one"), (new, "two")):
            folder.mkdir(parents=True)
            (folder / "slot").write_text(text)
        saves_ui.raw_backup(self.game, [old])
        plan = saves_ui.raw_plan(saves_ui.raw_source(self.game), [new])
        self.assertEqual([(p["path"], p["was"]) for p in plan["places"]], [(new, None)])

    def test_backups_made_before_places_were_recorded_still_restore(self):
        saves_ui.raw_backup(self.game, [self.a])
        source = saves_ui.raw_source(self.game)
        (source / saves_ui._ORIGINS).unlink()
        self.assertTrue(saves_ui.raw_backup(self.game, [self.a])["unchanged"])
        self.a.write_text("two")
        self.assertIsNone(saves_ui.raw_plan(source, [self.a])["places"][0]["was"])
        saves_ui.raw_restore(self.game, [self.a], source=source)
        self.assertEqual(self.a.read_text(), "first")

    def test_path_inside_another_one_is_copied_once(self):
        folder = self.root / "saves"
        folder.mkdir()
        (folder / "slot").write_text("one")
        for paths in ([folder, folder / "slot"], [folder / "slot", folder]):
            self.assertEqual(saves_ui.raw_backup(self.game, paths)["fileCount"], 1)
            (folder / "slot").write_text("two")
            saves_ui.raw_restore(self.game, paths)
            self.assertEqual((folder / "slot").read_text(), "one")

    def test_folder_added_around_a_saved_file_keeps_older_backups(self):
        folder = self.root / "saves"
        folder.mkdir()
        (folder / "slot").write_text("one")
        saves_ui.raw_backup(self.game, [folder / "slot"])
        (folder / "slot").write_text("two")
        saves_ui.raw_restore(self.game, [folder, folder / "slot"])
        self.assertEqual((folder / "slot").read_text(), "one")

    def test_links_in_a_save_folder_are_skipped_not_followed(self):
        folder, linked = self.root / "saves", self.root / "elsewhere"
        folder.mkdir()
        linked.mkdir()
        (linked / "big").write_text("x")
        (folder / "z:").symlink_to(linked)
        os.mkfifo(folder / "pipe")
        result = saves_ui.raw_backup(self.game, [folder])
        self.assertEqual((result["fileCount"], result["missing"]), (0, 1))
        self.assertIn("only holds links", result["skipped"][0][1])
        self.assertEqual(saves_ui.raw_versions(self.game), [])
        (folder / "slot").write_text("one")
        result = saves_ui.raw_backup(self.game, [folder])
        self.assertEqual((result["fileCount"], result["missing"], len(result["skipped"])), (1, 0, 2))
        (folder / "slot").write_text("two")
        saves_ui.raw_restore(self.game, [folder])
        self.assertEqual((folder / "slot").read_text(), "one")
        self.assertTrue((folder / "z:").is_symlink())

    def test_a_picked_link_is_backed_up_and_stays_a_link(self):
        link, file_link = self.root / "link", self.root / "file link"
        folder = self.root / "real"
        folder.mkdir()
        (folder / "slot").write_text("one")
        link.symlink_to(folder)
        file_link.symlink_to(self.a)
        saves_ui.raw_backup(self.game, [link, file_link])
        (folder / "slot").write_text("two")
        self.a.write_text("two")
        saves_ui.raw_restore(self.game, [link, file_link])
        self.assertEqual(((folder / "slot").read_text(), self.a.read_text()), ("one", "first"))
        self.assertTrue(link.is_symlink() and file_link.is_symlink())

    def test_half_a_backup_from_a_crash_is_cleared(self):
        half = saves_ui.raw_root(self.game) / ".new-dead" / "snapshot"
        half.mkdir(parents=True)
        saves_ui.raw_backup(self.game, [self.a])
        self.assertFalse(half.parent.exists())
        self.assertEqual(len(saves_ui.raw_versions(self.game)), 1)

    def test_cut_off_restore_can_be_put_back(self):
        self.b.write_text("half")
        work = save_safety.NAGO_SAVE_BACKUPS / "recovery" / "x"
        work.mkdir(parents=True)
        (work / "0").write_text("before")
        new = self.root / "new"
        new.write_text("kept")
        (work / "files.json").write_text(json.dumps({str(self.a): "0", str(new): None}))
        copying = work.parent / "still-copying"
        copying.mkdir()
        self.assertEqual(save_safety.interrupted_restores(), [work])
        self.assertFalse(copying.exists())
        self.assertEqual(save_safety.restore_folders(work), [str(self.root)])
        self.assertEqual(save_safety.put_back(work), [])
        self.assertEqual((self.a.read_text(), new.read_text()), ("before", "kept"))
        self.assertEqual(save_safety.interrupted_restores(), [])

    def test_put_back_keeps_the_copy_when_a_folder_is_missing(self):
        work = save_safety.NAGO_SAVE_BACKUPS / "recovery" / "x"
        work.mkdir(parents=True)
        (work / "0").write_text("before")
        gone = self.root / "drive" / "save"
        (work / "files.json").write_text(json.dumps({str(gone): "0"}))
        self.assertEqual(save_safety.put_back(work), [str(gone)])
        self.assertFalse(gone.parent.exists())
        self.assertTrue((work / "0").exists())

    def test_ludusavi_folder_names(self):
        for title, folder in (("F.E.A.R.", "F.E.A.R_"), (".hack//G.U.", "_hack__G.U_"),
                              ("Demo: Two", "Demo_ Two"), ("Demo", "Demo"),
                              ("***", "ludusavi-renamed-Kioq")):
            self.assertEqual(saves_ui.ludusavi_folder_name(title), folder)
            mapping = self.root / "lud" / folder / "mapping.yaml"
            mapping.parent.mkdir(parents=True)
            mapping.write_text("")
            self.assertEqual(saves_ui.ludusavi_backup_folder(str(self.root / "lud"), title), mapping.parent)

    def test_ludusavi_backup_with_nothing_new_says_so(self):
        def backup(change, *files):
            data = {"games": {"-K-": {"change": change, "files": {
                str(i): {"change": c} for i, c in enumerate(files)}}}}
            with patch.object(engine, "_Session") as session:
                run = session.return_value.__enter__.return_value.run
                run.return_value = data
                result = engine.backup(self.game, "-K-")
            self.assertEqual(run.call_args.args[0][-2:], ["--", "-K-"])
            return result["fileCount"], result["unchanged"]
        self.assertEqual(backup("Same", "Same", "Same"), (2, True))
        self.assertEqual(backup("Different", "Same", "Removed"), (1, False))
        self.assertEqual(backup("New", "New"), (1, False))

    def slow_backup(self):
        """Edit Game with a Custom paths backup held open until release()."""
        import threading
        gate, real = threading.Event(), saves_ui.raw_backup
        self.addCleanup(gate.set)
        self.replace(saves_ui, "raw_backup", side_effect=lambda *a: (gate.wait(5), real(*a))[1])
        con = self.connect()
        con.execute("INSERT INTO games(id,name,exe_path,game_type,use_ludusavi,custom_save_paths) "
                    "VALUES (1,'Demo','/g','native',0,?)", (json.dumps([str(self.a)]),))
        con.commit()
        from nago_launcher.game_dialog import GameDialog
        dialog = GameDialog({}, db.db_get_game(1))
        dialog._bk_backup_btn.click()
        return dialog, gate

    def saves_done(self):
        from nago_launcher.threads import _NAGOThread
        for _ in range(100):
            if not _NAGOThread.saves_busy():
                return
            QTest.qWait(20)
        self.fail("The save job never finished")

    def test_switching_the_source_does_not_end_a_running_backup(self):
        from nago_launcher.threads import _NAGOThread
        dialog, gate = self.slow_backup()
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(_NAGOThread.saves_busy())
        for source in (0, 1):
            dialog._bk_source_bar.changed.emit(source)
            QTest.qWait(20)
            self.assertFalse(dialog._bk_backup_btn.isEnabled())
            self.assertFalse(dialog._bk_restore_btn.isEnabled())
            self.assertIs(dialog._bk_state_stack.currentWidget(), dialog._bk_status)
        gate.set()
        self.saves_done()
        self.assertTrue(dialog._bk_backup_btn.isEnabled())
        self.assertIs(dialog._bk_state_stack.currentWidget(), dialog._bk_tiles_row)
        self.assertTrue(dialog._bk_manual_lbl.text().startswith("Backed up"))

    def test_backup_is_recorded_after_its_window_is_gone(self):
        from PyQt6 import sip
        dialog, gate = self.slow_backup()
        sip.delete(dialog)
        gate.set()
        self.saves_done()
        row = db.db_get_game(1)
        self.assertTrue(row["last_backup"])
        self.assertEqual(row["backup_summary"], "1 file(s) (0.0 MB) — manual")

    def test_restore_prompt_names_what_stays_and_where_it_goes(self):
        from PyQt6.QtWidgets import QMessageBox
        from nago_launcher.game_editor import backups
        saves_ui.raw_backup(self.game, [self.b, self.a])
        self.a.write_text("played")
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        ask = self.replace(backups.NAGOMessageBox, "question",
                           return_value=QMessageBox.StandardButton.No)
        self.show_custom_backups(lambda picker: 1)
        QTest.qWait(200)
        text = ask.call_args.args[2]
        self.assertRegex(text, r"• .*/a\n")
        self.assertRegex(text, r"no longer in Save paths:\n.*/b\n")
        self.assertIn("backed up first", text)
        self.assertEqual(self.a.read_text(), "played")

    def test_backup_with_a_missing_path_says_so(self):
        from nago_launcher.game_editor import backups
        warn = self.replace(backups.NAGOMessageBox, "warning")
        dialog = self.show_custom_backups(lambda picker: 0)
        dialog._run_manual_backup([str(self.a), str(self.root / "ini")])
        QTest.qWait(200)
        self.assertEqual(dialog._bk_manual_lbl.text(), "Backed up, 1 skipped")
        self.assertIn("ini: not there", dialog._bk_manual_lbl.toolTip())
        warn.assert_not_called()
        dialog._run_manual_backup([str(self.root / "ini")])
        QTest.qWait(200)
        self.assertIn("ini: not there", warn.call_args.args[2])

    def test_save_path_window_starts_where_windows_games_save(self):
        users = self.root / "pfx" / "drive_c" / "users"
        for name in ("Public", "ana", "steamuser"):
            (users / name).mkdir(parents=True)
        game = dict(id=1, game_type="proton", prefix_path=str(self.root / "pfx"), install_dir="/g")
        for expected in (users / "steamuser", users / "ana", "/g"):
            dialog = saves_ui.ManualPathsDialog(game, [])
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog._browse_start(), str(expected))
            if expected != "/g":
                expected.rmdir()

    def test_restoring_the_same_saves_asks_nothing(self):
        from nago_launcher.game_editor import backups
        saves_ui.raw_backup(self.game, [self.a])
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        ask = self.replace(backups.NAGOMessageBox, "question")
        worker = self.replace(backups, "ManualRestoreWorker")
        dialog = self.show_custom_backups(lambda picker: 1)
        QTest.qWait(200)
        ask.assert_not_called()
        worker.assert_not_called()
        self.assertEqual(dialog._bk_manual_lbl.text(), "Saves already match")
        self.assertEqual(dialog._bk_manual_cnt.text(), "1 backup")

    def test_old_title_only_backup_is_listed_but_not_deletable(self):
        old = saves_ui.NAGO_MANUAL_BACKUPS / "Demo"
        old.mkdir(parents=True)
        (old / "a").write_text("legacy")
        self.replace(saves_ui.RawBackupPicker, "_start_sizing")
        picker = saves_ui.RawBackupPicker(None, self.game, saves_ui.raw_versions(self.game))
        self.addCleanup(picker.deleteLater)
        self.assertEqual(picker.chosen()[1], "Demo")
        self.assertFalse(picker._del_btn.isEnabled())
        self.assertFalse(picker._del_all_btn.isEnabled())

    def test_manual_backup_empty_source_never_rotates_good_copy(self):
        saves_ui.raw_backup(self.game, [self.a])
        folder = self.root / "empty"
        folder.mkdir()
        self.assertTrue(saves_ui.raw_backup(self.game, [self.a, folder])["unchanged"])
        self.assertEqual(saves_ui.raw_backup(self.game, [folder])["fileCount"], 0)
        self.assertEqual((saves_ui.raw_source(self.game) / "a").read_bytes(), b"first")
        self.assertEqual(len(saves_ui.raw_versions(self.game)), 1)

    def test_previous_install_versions_are_restore_only(self):
        picker = saves_ui.RestoreVersionPickerDialog
        self.replace(picker, "_start_sizing")
        versions = [dict(root="/previous", name=".", recovery="252"), dict(root="/own", name=".")]
        dialog = picker(None, "Game", "Game", versions)
        self.assertFalse(dialog._del_btn.isEnabled())
        self.assertFalse(dialog._del_all_btn.isEnabled())
        self.assertEqual(dialog.chosen(), ("/previous", ".", "Game"))
        dialog._list.setCurrentRow(1)
        self.assertTrue(dialog._del_btn.isEnabled())
        self.assertFalse(dialog._del_all_btn.isEnabled())

    def test_same_version_name_distinguishes_earlier_match(self):
        picker = saves_ui.RestoreVersionPickerDialog
        self.replace(picker, "_start_sizing")
        versions = [dict(root="/fixture", name=".", title=title) for title in ("Old", "Demo")]
        dialog = picker(None, "Game", "Demo", versions)
        self.assertEqual(dialog.chosen(), ("/fixture", ".", "Old"))
        dialog._list.setCurrentRow(1)
        self.assertEqual(dialog.chosen(), ("/fixture", ".", "Demo"))
