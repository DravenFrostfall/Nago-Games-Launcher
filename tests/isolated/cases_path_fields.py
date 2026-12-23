"""The executable and install folder dropdowns, and the cards on the Game tab."""
import json
import os
import time
import unittest

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QFrame

from cases_dialog import DialogCase, GameDialog
from nago_launcher import theme
from nago_launcher.game_editor import path_fields
from nago_launcher.game_editor.graphics import _DX_RULES


class PathFieldCases(DialogCase):
    def setUp(self):
        super().setUp()
        self.game = self.root / "Some Game"
        for name in ("Launcher.exe", "bin/dx11/game.exe", "bin/dx12/game.exe",
                     "unins000.exe", "_redist/vc.exe", "pfx/drive_c/windows/x.exe", "data.pak"):
            path = self.game / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.dx12 = str(self.game / "bin/dx12/game.exe")

    def open(self, kind="proton", tool=False, **extra):
        row = dict(self.row(), game_type=kind, exe_path=self.dx12,
                   install_dir=str(self.game), is_tool=int(tool), **extra)
        d = GameDialog(self.config, row, as_tool=tool)
        d._target_screen = lambda: None
        self.addCleanup(d.close)
        d._lock_height()
        d.show()
        d._v2_go("game")
        self.app.processEvents()
        return d

    def listed(self, box):
        deadline = time.monotonic() + 10
        while getattr(box, "_scan", None) is not None and time.monotonic() < deadline:
            self.app.processEvents()
        box.showPopup()
        self.addCleanup(box.hidePopup)
        return [box.itemData(i) for i in range(box.count()) if box.itemData(i)]

    def pick(self, box, path):
        box._popup.item_selected.emit(box.findData(str(path)))
        box.hidePopup()

    def test_lists_the_games_programs_without_junk(self):
        for kind in ("proton", "gog"):
            with self.subTest(kind):
                d = self.open(kind)
                box = d._gog_exe_box if kind == "gog" else d._exe_box
                self.assertEqual(self.listed(box), [
                    str(self.game / p) for p in
                    ("Launcher.exe", "bin/dx11/game.exe", "bin/dx12/game.exe")]
                    + [path_fields._BROWSE])
                self.assertEqual(box.currentData(), self.dx12)
                self.pick(box, self.game / "bin/dx11/game.exe")
                self.assertEqual(d._current_exe_from_ui(), str(self.game / "bin/dx11/game.exe"))
                self.assertEqual(d._install_dir_input.text(), str(self.game))

    def test_short_label_never_reaches_the_saved_path(self):
        d = self.open()
        self.assertEqual(d._exe_box.label(d.exe_input.text()), "bin/dx12/game.exe")
        self.assertEqual(d.exe_input.text(), self.dx12)
        after = self.edit(lambda e: (
            e._install_dir_input.setText(str(self.game)), e.exe_input.setText(self.dx12)))
        self.assertEqual((after["exe_path"], after["install_dir"]), (self.dx12, str(self.game)))

    def test_paths_can_be_typed(self):
        d = self.open()
        for line, path in ((d.exe_input, str(self.exe)), (d._install_dir_input, str(self.root))):
            line.selectAll()
            QTest.keyClicks(line, path)
            self.assertEqual(line.text(), path)
        QTest.keyClick(d.exe_input, Qt.Key.Key_Down)
        self.assertTrue(d._exe_box._popup.isVisible())

    def test_install_folder_offers_only_this_games_folders(self):
        d = self.open()
        self.assertEqual(self.listed(d._install_dir_widget), [
            str(self.game), str(self.game / "bin"), str(self.game / "bin/dx12"),
            path_fields._BROWSE])

    def test_browse_row_opens_the_file_picker(self):
        for name, box_of in (("_browse_exe", lambda d: d._exe_box),
                             ("_browse_install_dir", lambda d: d._install_dir_widget)):
            calls = []
            self.replace(GameDialog, name, lambda *_: calls.append(1))
            box = box_of(self.open())
            self.listed(box)
            self.pick(box, path_fields._BROWSE)
            self.assertEqual(calls, [1])

    def test_opened_mid_scan_fills_in_when_done(self):
        d = self.open()
        box = d._exe_box
        self.listed(box)
        box.hidePopup()
        box._scan = object()
        box._programs = []
        box.showPopup()
        self.assertIn("Looking for programs…", [box.itemText(i) for i in range(box.count())])
        box._found(box._root, [str(self.game / "Launcher.exe"), self.dx12])
        self.assertTrue(box._popup.isVisible())
        self.assertGreaterEqual(box.findData(str(self.game / "Launcher.exe")), 0)
        self.assertNotIn("Looking for programs…", [box.itemText(i) for i in range(box.count())])

    def test_never_scans_a_home_folder_or_a_drive(self):
        home = os.path.expanduser("~")
        for folder in ("/", home, os.path.dirname(home), "", "relative", "/no/such/folder"):
            self.assertEqual(path_fields.scan_root(folder), "", folder)
        self.assertEqual(path_fields.scan_root(str(self.game)), str(self.game))

    def test_native_programs(self):
        (self.game / "start.sh").touch()
        elf = self.game / "game"
        elf.write_bytes(b"\x7fELF...")
        elf.chmod(0o755)
        text = self.game / "notes"
        text.write_text("hello")
        text.chmod(0o755)
        self.assertCountEqual(path_fields.find_programs(str(self.game), True),
                              [str(elf), str(self.game / "start.sh")])

    def test_game_tab_cards_fit_without_scrolling(self):
        if self.app.primaryScreen().availableGeometry().height() < 860:
            self.skipTest("the window is shorter than normal on this screen")
        theme._apply_stylesheet(self.app, self.config)
        self.addCleanup(self.app.setStyleSheet, "")
        seen = dict(dx_seen="dx12", dx_last="dx12", dx_key=_DX_RULES + ":x", reshade="addon:auto",
                    steam_opts=json.dumps({"reshade": "addon:auto"}))
        for kind, tool in (("proton", False), ("gog", False), ("steam", False),
                           ("native", False), ("proton", True)):
            with self.subTest(kind=kind, tool=tool):
                d = self.open(kind, tool, **seen)
                if kind == "proton":
                    d._use_nwjs_cb.setVisible(True)     # the fullest this tab gets
                self.app.processEvents()
                if getattr(d, "reshade", None) is not None:
                    self.assertTrue(d.reshade.hint.isVisible())
                    self.assertTrue(d.reshade.isAncestorOf(d.reshade.hint))
                page = d._v2_pages["game"]
                self.assertEqual(d.height(), 840)
                self.assertEqual(page.verticalScrollBar().maximum(), 0)
                self.assertGreaterEqual(len([f for f in page.widget().findChildren(QFrame)
                                             if f.objectName() == "displayCard"]), 2)
                if getattr(d, "companion", None) is not None and kind != "steam":
                    card = d.companion.parentWidget().parentWidget()    # field, card
                    self.assertEqual(card.objectName(), "displayCard")
                    self.assertFalse(card.isAncestorOf(d.store_url_input))


if __name__ == "__main__":
    unittest.main()
