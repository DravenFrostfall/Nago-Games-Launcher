"""Cross-check prefix layouts and late edits across editor, installer and launch."""
from pathlib import Path
from unittest.mock import patch

from cases_dialog import DialogCase
from nago_launcher import config, db, install_detect, prefix, prefix_install, prefix_recovery, saves
from nago_launcher.prefix_paths import has_wine_layout, remap_prefix_path
from profile_case import ProfileCase


class PrefixIntegrationTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.folder = self.root / "prefixes"
        self.folder.mkdir()
        config.merge_save_config({"prefixes_path": str(self.folder)})

    def test_imported_proton_install_matches_save_and_launcher_detection(self):
        top = self.folder / "Imported@1"
        data = top / "pfx"
        dc = data / "drive_c"
        launcher = dc / "Program Files/Rockstar Games/Launcher"
        launcher.mkdir(parents=True)
        exe = dc / "Games/Demo/Game.EXE"
        exe.parent.mkdir(parents=True)
        exe.touch()
        (dc / "WINDOWS").mkdir()
        (dc / "WINDOWS/system.exe").touch()
        (data / "dosdevices").mkdir()
        (data / "dosdevices/c:").symlink_to("../drive_c")
        (data / "system.reg").write_text(
            r"[Software\\Uninstall\\Demo]" + '\n"DisplayName"="Demo"\n')
        game = dict(id=1, game_type="proton", prefix_path=str(top))
        self.assertEqual(prefix.prepare_prefix_for_run(game), (str(top), ""))
        self.assertEqual(saves.wine_save_root(game), data)
        self.assertTrue(has_wine_layout(top, require_local=True))
        self.assertEqual(install_detect._scan_prefix_exes(top), {str(exe)})
        self.assertEqual(install_detect._scan_uninstall_keys(top)["Demo"]["DisplayName"], "Demo")
        self.assertEqual(install_detect._translate_wine_path(r"C:\Games\Demo", top), str(exe.parent))
        self.assertEqual(install_detect.compute_install_result(top, set(), {"Demo"})["exe"], str(exe))
        self.assertIn("Rockstar", dict(prefix.mangohud_launchers_in_prefix(str(top))))

    def test_stale_worker_cannot_overwrite_an_explicit_pin(self):
        initial = self.folder / "First@1"
        initial.mkdir()
        chosen = self.folder / "Shared"
        self.con.execute("INSERT INTO games(name,game_type,exe_path,prefix_path) VALUES ('Demo','proton','exe',?)",
                         (str(chosen),))
        self.con.commit()
        snapshot = dict(id=1, name="Demo", game_type="proton", prefix_path="")
        self.assertEqual(prefix.resolve_prefix(snapshot), chosen)
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(chosen))
        self.assertEqual(snapshot["prefix_path"], str(chosen))

    def test_regular_file_or_dangling_link_cannot_be_a_launch_prefix(self):
        path = self.folder / "file"
        path.touch()
        link = self.folder / "dangling"
        link.symlink_to(self.root / "missing")
        for bad in (path, link):
            self.assertTrue(prefix.prefix_location_error(bad))
            self.assertTrue(prefix.prepare_prefix_for_run({}, override=str(bad))[1])
        self.assertFalse((self.root / "missing").exists())

    def test_remap_requires_an_actual_descendant(self):
        for value in ("/pfx@12/demo", "/pfx@1/../elsewhere", "", "relative"):
            self.assertEqual(remap_prefix_path(value, "/pfx@1", "/target"), "")
        self.assertEqual(remap_prefix_path("/pfx@1/save", "/pfx@1", "/target"), "/target/save")

    def test_history_reservation_blocks_installer_move_even_when_offline(self):
        target = self.folder / "Demo@1"
        self.con.execute("INSERT INTO history(name,prefix_path,moved_at) VALUES ('Old',?,'2026')",
                         (str(target),))
        self.con.commit()
        pending = prefix_install.create_pending_prefix("Demo")
        data = dict.fromkeys(db._GAME_REQUIRED, "")
        data.update(name="Demo", game_type="proton", exe_path=str(pending / "game.exe"),
                    tmp_prefix_path=str(pending), tmp_prefix_identity=prefix_install.pending_identity(pending))
        with patch.object(prefix_install, "_move") as move:
            gid, path, warning = prefix_install.insert_entry(self.con, data, "")
            move.assert_not_called()
        self.assertTrue(warning)
        self.assertEqual(path, str(pending))
        self.assertEqual(db.db_get_game(gid)["prefix_path"], str(pending))

    def test_replaced_tool_prefix_is_rejected(self):
        folder = self.folder / "Demo@1"
        folder.mkdir()
        prepared = str(folder), (folder.stat().st_dev, folder.stat().st_ino)
        folder.rename(self.root / "original")
        folder.mkdir()
        with self.assertRaises(OSError):
            prefix_recovery.tool_prefix(self.con, dict(id=1), "Demo", "", prepared)


class PrefixEditorTests(DialogCase):
    def test_editor_and_save_keep_original_path_when_selecting_an_alias(self):
        top = self.root / "shared"
        (top / "pfx").mkdir(parents=True)
        self.con.execute("UPDATE games SET is_tool=1, prefix_owned=1, prefix_path=? WHERE id=1",
                         (str(top),))
        self.con.commit()

        def change(dialog):
            index = dialog._add_or_select_custom_prefix(str(top / "pfx"))
            dialog._prefix_combo.setCurrentIndex(index)
            self.assertEqual(dialog._prepare_editor_prefix(), (str(top), ""))

        row = self.edit(change)
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(top), 1))

    def test_new_tool_prefix_survives_title_change_and_preserves_existing_folder(self):
        config.merge_save_config({"prefixes_path": str(self.root)})
        existing = self.root / "Demo@1"
        existing.mkdir()
        self.con.execute("UPDATE games SET is_tool=1, prefix_owned=0, prefix_path=? WHERE id=1",
                         (str(self.root / "borrowed"),))
        self.con.commit()
        used = []

        def change(dialog):
            dialog._prefix_combo.setCurrentIndex(0)
            path, error = dialog._prepare_editor_prefix(installer=True)
            self.assertFalse(error)
            self.assertNotEqual(path, str(existing))
            self.assertTrue(Path(path).is_dir())
            used.append(path)
            dialog.name_input.setPlainText("Renamed Tool")
            self.assertEqual(dialog._prepare_editor_prefix(), (path, ""))

        row = self.edit(change)
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (used[0], 1))
        self.assertTrue(existing.is_dir())
