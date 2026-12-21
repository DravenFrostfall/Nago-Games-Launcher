"""Portable native app imports, card actions and independent lifetime."""
from pathlib import Path
import time
from unittest.mock import Mock, patch

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QLabel, QMenu, QWidgetAction

from cases_dialog import DialogCase
from nago_launcher import cards, companions, db, main_window, removal
from nago_launcher.game_editor import companion


class CompanionTests(DialogCase):
    def setUp(self):
        super().setUp()
        self.replace(companions, "NAGO_HOME", self.root / "profile")
        self.replace(removal, "NAGO_HOME", companions.NAGO_HOME)
        self.source = self.root / "Red Dead Manager"
        (self.source / "data").mkdir(parents=True)
        (self.source / "data/settings").write_text("settings")
        self.entry = self.source / "run.sh"
        self.entry.write_text("#!/bin/sh\nprintf '%s' \"$PWD\" > started\n")
        self.entry.chmod(0o751)

    def test_import_preserves_folder_and_never_overwrites(self):
        entry = Path(companions.import_app(self.source, self.entry))
        self.assertEqual(entry.stat().st_mode & 0o777, 0o751)
        self.assertFalse((entry.parent / "started").exists())
        self.entry.write_text("changed")
        other = Path(companions.import_app(self.source, self.entry))
        self.assertNotEqual(entry.parent, other.parent)
        self.assertNotEqual(entry.read_text(), other.read_text())
        self.assertEqual((entry.parent / "data/settings").read_text(), "settings")
        self.assertEqual(companions.app_folder(entry), entry.parent)
        companions.launch(entry)
        result = entry.parent / "started"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (result.exists() and result.stat().st_size):
            time.sleep(.01)
        self.assertEqual(result.read_text(), str(entry.parent))
        self.assertFalse((self.source / "started").exists())
        self.assertEqual(self.row()["playtime_minutes"], 42)

    def test_script_fallbacks_and_invalid_files(self):
        self.entry.chmod(0o600)
        self.assertEqual(companions.command(self.entry), ["bash", str(self.entry)])
        script = self.source / "tool.py"
        script.write_text("print(1)")
        self.assertEqual(companions.command(script), ["python3", str(script)])
        with self.assertRaises(ValueError):
            companions.command(self.exe)
        with self.assertRaises(ValueError):
            companions.command(self.source / "missing")
        self.assertEqual(companions.command("/bin/true"), ["/bin/true"])

    def test_import_refuses_escape_and_recursive_copy(self):
        with self.assertRaises(ValueError):
            companions.import_app(self.root, self.entry)
        with self.assertRaises(ValueError):
            companions.import_app(self.source, Path("/bin/true"))
        (self.source / "outside").symlink_to(self.root)
        with self.assertRaises(ValueError):
            companions.import_app(self.source, self.entry)
        self.assertEqual(list(companions.storage().iterdir()), [])

    def test_relative_link_must_stay_inside_after_relocation(self):
        (self.source / "alias").symlink_to(Path("..") / self.source.name / "run.sh")
        with self.assertRaises(ValueError):
            companions.import_app(self.source, self.entry)
        self.assertEqual(list(companions.storage().iterdir()), [])

    def test_save_reuse_clear_and_offline_edit(self):
        def choose(dialog):
            field = dialog.companion
            field.showPopup()
            with patch.object(companion.QFileDialog, "getExistingDirectory", return_value=str(self.source)), \
                 patch.object(companion.QFileDialog, "getOpenFileName", return_value=(str(self.entry), "")):
                field._on_item_selected(field.findData("import"))
            self.assertEqual(field.name.text(), "Red Dead Manager")
            field.name.setText("Mod Manager")

        with patch.object(companion.NAGOMessageBox, "exec") as prompt, patch.object(
                companion.NAGOMessageBox, "result_label", return_value="Reuse"):
            first = self.edit(choose)
            prompt.assert_not_called()
            second = self.edit(choose)
            prompt.assert_called_once()
        self.assertEqual(first["companion_name"], "Mod Manager")
        self.assertEqual(first["companion_path"], second["companion_path"])
        self.assertEqual(len(list(companions.storage().iterdir())), 1)
        managed = Path(first["companion_path"])
        with patch.object(companions, "import_app", side_effect=AssertionError):
            def select_copy(dialog):
                field = dialog.companion
                field.showPopup()
                with patch.object(companion.QFileDialog, "getExistingDirectory", return_value=str(managed.parent)), \
                     patch.object(companion.QFileDialog, "getOpenFileName", return_value=(str(managed), "")):
                    field._on_item_selected(field.findData("import"))
                self.assertIsNone(field.folder)
            self.edit(select_copy)
        self.edit(lambda d: d.companion.remove.click())
        self.assertEqual(self.row()["companion_path"], "")
        self.assertTrue(managed.exists())

        def link(dialog):
            field = dialog.companion
            field.showPopup()
            with patch.object(companion.QFileDialog, "getOpenFileName", return_value=(str(self.entry), "")):
                field._on_item_selected(field.findData("link"))
            self.assertIsNone(field.folder)
        self.edit(link)
        self.entry.rename(self.source / "offline.sh")
        self.assertEqual(self.edit(lambda d: None)["companion_path"], str(self.entry))

    def test_catalog_outlives_game_and_keeps_per_game_names(self):
        path = companions.import_app(self.source, self.entry)
        self.edit(lambda d: d.companion._select(path, "Original"))
        removal.remove_row(self.row())
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES ('Other','proton',?)",
                         (str(self.exe),))
        self.con.commit()
        self.game_id = 2

        def pick(dialog):
            field = dialog.companion
            field.showPopup()
            self.assertEqual([field.itemData(i) for i in range(2)], ["link", "import"])
            self.assertIn("mod managers", field._popup._rows[0].toolTip())
            self.assertIn("hardlinks", field._popup._rows[1].toolTip())
            self.assertEqual(field.itemText(3), "Original")
            QTest.mouseClick(field._popup._rows[3], Qt.MouseButton.LeftButton)
            self.assertEqual(field.name.text(), "Original")
            self.assertIn(path, field.toolTip())
            field.name.setText("Custom")
            field.showPopup()
            with patch.object(companion.QFileDialog, "getOpenFileName", return_value=("", "")):
                field._on_item_selected(field.findData("link"))
            self.assertEqual(field.path, path)
            self.assertEqual(field.name.text(), "Custom")

        with patch.object(companions, "import_app", side_effect=AssertionError):
            result = self.edit(pick)
        self.assertEqual(result["companion_name"], "Custom")
        self.assertEqual(result["companion_path"], path)
        self.assertEqual(self.con.execute("SELECT name FROM companions").fetchall(), [("Original",)])
        self.edit(lambda d: d.companion.remove.click())
        self.assertTrue(Path(path).exists())
        Path(path).rename(Path(path).with_name("offline.sh"))

        def check_missing(dialog):
            field = dialog.companion
            field.showPopup()
            self.assertEqual(field.count(), 2)
            field.hidePopup()

        self.edit(check_missing)

    def test_catalog_migration_from_history_excludes_external_links(self):
        path = companions.import_app(self.source, self.entry)
        self.con.execute("UPDATE games SET companion_name='Manager', companion_path=?", (path,))
        self.con.commit()
        removal.history_add(self.row(), remove=True)
        self.con.execute("INSERT INTO games(name,game_type,exe_path,companion_path) VALUES ('Other','proton',?,?)",
                         (str(self.exe), str(self.entry)))
        self.con.execute("DROP TABLE companions")
        self.con.commit()
        db.init_db()
        self.assertEqual(self.con.execute("SELECT path FROM companions").fetchall(), [(path,)])

    def test_history_and_permanent_removal_preserve_application(self):
        path = companions.import_app(self.source, self.entry)
        self.con.execute("UPDATE games SET companion_name='Manager', companion_path=?", (path,))
        self.con.commit()
        hid = removal.history_add(self.row(), remove=True)
        self.assertEqual(removal.history_rows()[0]["companion_path"], path)
        window = Mock(library_page=self.page)
        main_window.MainWindow._restore_from_history(window, hid)
        game = db.db_get_game(2)
        self.assertEqual(game["companion_path"], path)
        self.assertEqual(game["companion_name"], "Manager")
        removal.remove_row(game)
        removal._wipe_entry_data(game)
        self.assertTrue(Path(path).exists())
        self.assertTrue(removal._companion_conflict(Path(path).parent / "data"))
        self.assertTrue(removal._companion_conflict(companions.NAGO_HOME))

    def test_readding_game_from_history_keeps_shortcut(self):
        self.con.execute("UPDATE games SET game_type='native', companion_path=?", (str(self.entry),))
        self.con.commit()
        removal.history_add(self.row(), remove=True)
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES ('Demo','native',?)",
                         (str(self.exe),))
        removal.restore_from_history(self.con, 2, "native", "", str(self.exe), "Demo", {},
                                     confirm=lambda *_: True)
        self.con.commit()
        self.assertEqual(db.db_get_game(2)["companion_path"], str(self.entry))

    def test_prefix_owner_cannot_delete_its_own_companion(self):
        prefix = self.root / "Game@1"
        (prefix / "drive_c").mkdir(parents=True)
        (prefix / "system.reg").touch()
        shortcut = prefix / "drive_c" / "tool.sh"
        shortcut.symlink_to(self.entry)
        self.con.execute("UPDATE games SET companion_path=?, prefix_path=?, prefix_owned=1",
                         (str(shortcut), str(prefix)))
        self.con.commit()
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertIn("companion", removal._prefix_refusal(prefix, exclude_id=1))
        self.assertFalse(removal._move_to_trash(prefix))
        self.assertTrue(shortcut.is_file())

    def test_link_inside_removal_target_is_protected(self):
        self.con.execute("UPDATE games SET companion_path=?", (str(self.entry),))
        self.con.commit()
        game = self.row()
        self.assertTrue(removal._companion_conflict(self.source))
        removal.history_add(game, remove=True)
        self.assertTrue(removal._companion_conflict(self.source))
        self.con.execute("DELETE FROM history")
        self.con.commit()
        self.assertTrue(removal._companion_conflict(self.source, game))
        self.assertTrue(self.entry.is_file())

    def test_running_card_launches_companion_and_opens_its_folder(self):
        self.con.execute("UPDATE games SET companion_name='Mod Manager', companion_path=?", (str(self.entry),))
        self.con.commit()
        self.page.reload()
        card = self.page._cards[1]
        card.set_running(True)
        event = Mock()
        event.globalPos.return_value = QPoint()

        def actions(menu):
            return {label.text(): action for action in menu.actions() if isinstance(action, QWidgetAction)
                    for label in action.defaultWidget().findChildren(QLabel) if label.text()}

        def pick(menu, pos):
            top = actions(menu)
            self.assertEqual(menu.actions()[1], top["Mod Manager"])
            self.assertIn("Game Log", actions(top["Open"].menu()))
            return top["Mod Manager"] if launch else actions(top["Open"].menu())["Companion Folder"]

        with patch.object(QMenu, "exec", pick), patch.object(companions, "launch") as start, \
                patch.object(cards.subprocess, "Popen") as opener:
            launch = True
            card.contextMenuEvent(event)
            launch = False
            card.contextMenuEvent(event)
        start.assert_called_once_with(str(self.entry))
        opener.assert_called_once_with(["xdg-open", str(self.source)])
