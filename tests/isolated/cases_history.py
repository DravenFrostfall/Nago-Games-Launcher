"""History: moving games there, restoring, merging and removing them."""
import json
import shutil
import sqlite3
import threading
import time
from unittest.mock import Mock, patch

from PyQt6.QtCore import QPoint, QTimer
from PyQt6.QtWidgets import QApplication, QLabel

from nago_launcher import (
    art_store, backup_engine, common, db, library_page, main_window, optiscaler, pages,
    removal, tools,
)
from cases_quit import WindowCase

ART = common.ART_PATH
BACKUPS = backup_engine.GAME_BACKUPS


def prefix(path):
    (path / "drive_c" / "windows").mkdir(parents=True)
    (path / "system.reg").write_text("WINE REGISTRY Version 2\n")
    (path / "user.reg").write_text("WINE REGISTRY Version 2\n")
    return path


class HistoryCase(WindowCase):
    def setUp(self):
        super().setUp()
        for folder in (ART, BACKUPS, tools._game_shader_cache_dir(0).parent,
                       optiscaler._game_data_dir(0).parent):
            shutil.rmtree(folder, ignore_errors=True)
        self.con = self.connect()
        self.library, self.page = self.win.library_page, self.win.history_page
        self.ask = self.replace(library_page, "NAGOMessageBox").return_value
        self.ask.result_label.return_value = "Move"
        self.trash_works = True

        def trash(path):
            if self.trash_works:
                shutil.rmtree(path)
            return self.trash_works
        self.replace(removal, "_move_to_trash", trash)
        self.replace(library_page, "_move_to_trash", trash)
        # The disposable profile can be in /tmp, where NAGO never deletes.
        unsafe = removal._unsafe_delete_target
        self.replace(removal, "_unsafe_delete_target", lambda path, **kw:
                     "" if unsafe(path, **kw) == "inside a system folder" else unsafe(path, **kw))
        self.replace(removal, "_trash_or_delete_path",
                     lambda path: "trashed" if trash(path) else "failed")

    def spin(self, done, seconds=8):
        end = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.002)

    def add(self, table="games", **values):
        row = dict(name="Demo", game_type="native", exe_path="/g/demo", playtime_minutes=42)
        if table == "history":
            row["moved_at"] = "2026-01-01"
        row.update(values)
        rid = self.con.execute(
            f"INSERT INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})",
            tuple(row.values())).lastrowid
        self.con.commit()
        if table == "games":
            self.library.reload()
        return rid

    def rows(self):
        return removal.history_rows()

    def move(self, gid):
        self.library._move_to_history(gid)
        self.spin(lambda: not removal.HISTORY_BACKUPS)
        self.assertIsNone(db.db_get_game(gid))
        return self.rows()[-1]["id"]

    def restore(self, hid):
        self.win._restore_from_history(hid)
        return db.db_get_game(self.con.execute("SELECT MAX(id) FROM games").fetchone()[0])

    def remove(self, hid, *switches):
        """Remove with these switches on. Returns the dialog."""
        seen = []

        def answer(dialog):
            seen.append(dialog)
            for key, switch in dialog.sw.items():
                switch.setChecked(key in switches)
            self.held = dialog._ok.holdRequired()
            dialog._accepted = True
        self.page.refresh()
        with patch.object(removal.RemoveEntryDialog, "exec", answer):
            self.page._remove(hid)
        return seen[0] if seen else None

    def file(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def backup(self, key):
        return self.file(BACKUPS / str(key) / "manual" / "save").parent.parent


class MoveTests(HistoryCase):
    def test_restore_brings_back_name_playtime_cover_and_saves_only(self):
        cover = self.file(ART / "Demo_9.png")
        gid = self.add(cover_path=str(cover), cover_src="https://x/c.png", rating=4.5,
                       custom_save_paths='["/s"]', use_ludusavi=0, hdr_enabled=1, reshade="standard:auto")
        backups = self.backup(gid)
        game = self.restore(self.move(gid))
        self.assertEqual([game[k] for k in ("name", "playtime_minutes", "rating", "cover_path",
                                            "cover_src", "custom_save_paths", "backup_key")],
                         ["Demo", 42, 4.5, str(cover), "https://x/c.png", '["/s"]', str(gid)])
        self.assertTrue(cover.exists() and backups.exists())
        # Owner's choice: the other settings start over.
        self.assertEqual((game["hdr_enabled"], game["reshade"]), (0, ""))
        self.assertEqual(self.library._cards[game["id"]].game["cover_path"], str(cover))

    def test_the_shader_cache_goes_with_the_move(self):
        for works in (True, False):
            self.trash_works = works
            gid = self.add()
            cache = self.file(tools._game_shader_cache_dir(gid) / "x").parent
            self.move(gid)
            self.spin(lambda: not cache.exists())

    def test_startup_removes_only_caches_of_games_that_are_gone(self):
        root = tools._game_shader_cache_dir(0).parent
        kept = [self.file(root / name / "x") for name in ("1", "2", "notes")]
        gone = self.file(root / "77" / "x")
        (root / "78").symlink_to(self.root)
        removal.sweep_shader_caches()
        self.assertFalse(gone.parent.exists())
        self.assertTrue(all(f.exists() for f in kept) and self.root.exists())
        with patch.object(removal, "db_con", side_effect=sqlite3.OperationalError):
            self.file(gone)
            removal.sweep_shader_caches()
        self.assertTrue(gone.exists())

    def test_an_icon_still_downloading_reaches_the_restored_game(self):
        from cases_artwork import Reply, picture
        hid = self.move(self.add())
        gate = threading.Event()
        self.addCleanup(gate.set)

        def download(_url, timeout=30):
            gate.wait(10)
            return Reply(picture("red"))
        self.replace(art_store, "_img_get", download)
        art_store.apply_choice(("history", hid), "icon", ("url", "x"))
        gid = self.restore(hid)["id"]
        gate.set()
        self.spin(lambda: db.db_get_game(gid)["icon_path"])

    def test_a_failed_restore_changes_nothing_and_frees_the_database(self):
        hid = self.move(self.add())
        written = []

        def message(*_args):
            with sqlite3.connect(db.DB_PATH, timeout=0.2) as con:
                written.append(con.execute("UPDATE games SET rating=1").rowcount)
        self.box.critical.side_effect = message
        with patch.object(main_window, "history_cats_to_game", side_effect=RuntimeError("no")):
            self.win._restore_from_history(hid)
        self.assertEqual(written, [2])
        self.assertEqual([r["id"] for r in self.rows()], [hid])


class MergeTests(HistoryCase):
    def test_moving_a_game_again_leaves_nothing_of_the_old_entry(self):
        old_icon, old_cover = self.file(ART / "icons/history_1.png"), self.file(ART / "Demo_55.png")
        settings = self.file(optiscaler._game_data_dir(55) / "OptiScaler.ini").parent
        self.add("history", game_type="steam", exe_path="620", store_key="620", backup_key="55",
                 steam_opti_id=55, icon_path=str(old_icon), cover_path=str(old_cover),
                 playtime_minutes=100, ludusavi_title="Demo", ludusavi_confirmed=1)
        backups = self.backup(55)
        new_cover = self.file(ART / "Demo_9.png")
        hid = self.move(self.add(game_type="steam", exe_path="620", cover_path=str(new_cover)))
        row, = self.rows()
        self.assertEqual((row["id"], row["playtime_minutes"], row["backup_key"], row["ludusavi_title"],
                          row["cover_path"], row["icon_path"]),
                         (hid, 100, "55", "Demo", str(new_cover), str(old_icon)))
        self.assertTrue(backups.exists() and old_icon.exists())
        self.assertFalse(old_cover.exists() or settings.exists())

    def test_an_old_entry_with_its_own_files_stays(self):
        old = prefix(self.root / "old")
        game = dict(game_type="gog", gog_id="1234", prefix_owned=1)
        for has_prefix in (True, False):
            with self.subTest(prefix=has_prefix):
                self.con.execute("DELETE FROM history")
                first = self.add("history", **game, store_key="1234", backup_key="55",
                                 prefix_path=str(old) if has_prefix else "")
                gid = self.add(**game, prefix_path=str(self.root / "new"))
                self.backup(55), self.backup(gid)
                self.move(gid)
                self.assertEqual([(r["id"] == first, r["backup_key"]) for r in self.rows()],
                                 [(True, "55"), (False, str(gid))])

    def test_a_shared_prefix_keeps_no_old_entry(self):
        shared = prefix(self.root / "shared")
        game = dict(game_type="gog", gog_id="1234", prefix_path=str(shared), prefix_owned=1)
        self.add("history", **game, store_key="1234")
        self.move(self.add(**game))
        self.assertEqual(len(self.rows()), 1)

    def test_restoring_onto_a_library_game(self):
        """No question without differing settings, and nothing of the game's is lost."""
        icon, own = self.file(ART / "icons/history_1.png"), self.file(ART / "icons/Demo_3.png")
        gid = self.add(game_type="steam", exe_path="620", env_vars="KEEP=1", icon_path=str(own))
        hid = self.add("history", game_type="steam", exe_path="620", store_key="620",
                       playtime_minutes=100, steam_opti_id=55, icon_path=str(icon))
        settings = self.file(optiscaler._game_data_dir(55) / "OptiScaler.ini").parent
        self.win._restore_from_history(hid)
        self.box.assert_not_called()
        game = db.db_get_game(gid)
        self.assertEqual((game["playtime_minutes"], game["env_vars"], game["icon_path"]),
                         (100, "KEEP=1", str(own)))
        self.assertEqual(self.library._cards[gid].game["playtime_minutes"], 100)
        self.assertFalse(icon.exists() or settings.exists())
        self.assertEqual(self.rows(), [])

    def test_replacing_steam_settings_drops_the_ones_replaced(self):
        for answer in ("Cancel", "Keep current", "Replace"):
            with self.subTest(answer):
                self.con.execute("DELETE FROM history")
                gid = self.add(game_type="steam", exe_path=answer, steam_opts="mine")
                hid = self.add("history", game_type="steam", exe_path=answer, store_key=answer,
                               steam_opts="old", steam_opti_id=500 + gid)
                mine, old = (self.file(optiscaler._game_data_dir(i) / "OptiScaler.ini").parent
                             for i in (gid, 500 + gid))
                self.box.return_value.result_label.return_value = answer
                self.win._restore_from_history(hid)
                self.assertEqual((db.db_get_game(gid)["steam_opts"], mine.exists(), old.exists(), len(self.rows())),
                                 {"Cancel": ("mine", True, True, 1), "Keep current": ("mine", True, False, 0),
                                  "Replace": ("old", False, True, 0)}[answer])

    def test_the_entry_stays_while_its_old_prefix_does(self):
        old = prefix(self.root / "old")
        self.add(game_type="gog", gog_id="1234", prefix_path=str(prefix(self.root / "new")))
        icon = self.file(ART / "icons/history_1.png")
        hid = self.add("history", game_type="gog", gog_id="1234", store_key="1234", backup_key="55",
                       prefix_path=str(old), prefix_owned=1, icon_path=str(icon))
        self.win._restore_from_history(hid)
        row, = self.rows()
        self.assertEqual((row["prefix_path"], row["icon_path"]), (str(old), ""))
        self.assertIn("still in History", self.win.status_lbl.text())
        self.remove(hid, "prefix")
        self.spin(lambda: not old.exists())
        self.assertEqual((self.rows(), icon.exists()), ([], True))

    def test_a_failed_merge_says_so_and_keeps_the_icon(self):
        self.add(game_type="steam", exe_path="620", icon_path=str(self.file(ART / "icons/Demo_3.png")))
        icon = self.file(ART / "icons/history_1.png")
        hid = self.add("history", game_type="steam", exe_path="620", store_key="620", icon_path=str(icon))
        with patch.object(main_window, "history_saves_to_game", side_effect=RuntimeError("no")):
            self.win._restore_from_history(hid)
        self.box.critical.assert_called_once()
        self.assertTrue(icon.exists() and self.rows())


class RemoveTests(HistoryCase):
    def entry(self):
        """A Proton game in History with everything that can be left behind."""
        self.pfx, self.folder = prefix(self.root / "pfx"), self.root / "Demo Game"
        exe = self.file(self.folder / "demo.exe")
        gid = self.add(game_type="proton", exe_path=str(exe), install_dir=str(self.folder),
                       prefix_path=str(self.pfx), prefix_owned=1,
                       cover_path=str(self.file(ART / "Demo_3.png")),
                       icon_path=str(self.file(ART / "icons/Demo_3.png")))
        self.saves = self.backup(gid)
        return self.move(gid)

    def test_everything_can_go(self):
        hid = self.entry()
        dialog = self.remove(hid, "prefix", "install", "backups")
        self.assertEqual(set(dialog.sw), {"prefix", "install", "backups"})
        self.assertTrue(self.held)
        self.assertIn("from History?", dialog.findChildren(QLabel)[2].text())
        self.spin(lambda: not (self.pfx.exists() or self.folder.exists() or self.saves.exists()))
        self.assertEqual([f for f in ART.rglob("*") if f.is_file()], [])
        self.assertEqual(self.rows(), [])

    def test_nothing_goes_unasked(self):
        hid = self.entry()
        self.remove(hid)
        self.assertFalse(self.held)
        self.assertTrue(self.pfx.exists() and self.folder.exists() and self.saves.exists())

    def test_another_games_prefix_and_backups_are_refused(self):
        hid = self.entry()
        self.add(name="Other", game_type="proton", exe_path="/o/other.exe", prefix_path=str(self.pfx),
                 backup_key=self.rows()[0]["backup_key"])
        dialog = self.remove(hid, "prefix", "backups")
        self.assertFalse(dialog.sw["prefix"].isEnabled())
        self.assertNotIn("backups", dialog.sw)
        self.assertTrue(self.pfx.exists() and self.saves.exists())

    def test_a_refused_trash_is_reported(self):
        hid = self.entry()
        self.trash_works = False
        offered = []
        self.library.trash_refused.connect(lambda _name, job: offered.extend(job["paths"]))
        self.ask.result_label.return_value = "Delete Permanently"
        self.remove(hid, "backups")
        self.spin(lambda: offered and not self.saves.exists())
        self.assertEqual(offered, [self.saves])

    def test_removing_waits_for_the_backup(self):
        saves = self.file(self.root / "saves" / "a").parent
        gid = self.add(use_ludusavi=0, custom_save_paths=json.dumps([str(saves)]))
        gate, run = threading.Event(), library_page.ManualBackupWorker.run
        self.addCleanup(gate.set)
        self.replace(library_page.ManualBackupWorker, "run", lambda w: (gate.wait(10), run(w)))
        self.library._move_to_history(gid)
        hid = self.rows()[0]["id"]
        self.assertIsNone(self.remove(hid))
        self.assertIn("Still backing up", self.win.status_lbl.text())
        self.assertTrue(self.rows())
        gate.set()
        self.spin(lambda: not removal.HISTORY_BACKUPS)
        self.assertIn("backups", self.remove(hid, "backups").sw)
        self.spin(lambda: not (BACKUPS / str(gid)).exists())


class PageTests(HistoryCase):
    def listed(self):
        return [w.row["name"] for i in range(self.page._lay.count())
                if isinstance(w := self.page._lay.itemAt(i).widget(), pages._HistRow)]

    def test_hidden_games_stay_hidden(self):
        self.move(self.add(name="Shown"))
        hid = self.move(self.add(name="Secret", hidden=1, exe_path="/g/s"))
        self.win.show()
        self.win._show_history()
        eye = self.win._show_hidden_btn
        self.assertEqual((self.listed(), eye.isEnabled(), self.win._page_count.text()), (["Shown"], True, "1"))
        self.assertFalse(self.win.add_btn.isEnabled())
        eye.click()
        self.assertEqual(self.listed(), ["Secret"])
        self.assertEqual(self.restore(hid)["hidden"], 1)
        self.assertIn("hidden games", self.win.status_lbl.text())
        self.assertEqual(self.page._empty.findChildren(QLabel)[0].text(), "Nothing hidden")
        # Each page keeps its own eye.
        self.win._show_library()
        self.assertFalse(eye.isChecked())
        self.win._show_history()
        self.assertTrue(eye.isChecked())

    def test_rows_are_reused(self):
        ids = [self.add("history", name=f"Game {i}", exe_path=f"/g/{i}", moved_at=f"2026-01-0{i}",
                        categories='[[1, "RPG"]]') for i in range(1, 5)]
        self.win.show()
        self.win._show_history()
        first = dict(self.page._row_widgets)
        with patch.object(pages, "db_con", side_effect=AssertionError):
            self.page.set_filter("2")
            self.assertEqual(self.listed(), ["Game 2"])
            self.page.set_filter("")
        self.assertEqual(self.listed(), ["Game 4", "Game 3", "Game 2", "Game 1"])
        self.con.execute("UPDATE history SET name='New' WHERE id=?", (ids[0],))
        self.con.execute("DELETE FROM history WHERE id=?", (ids[1],))
        self.con.commit()
        self.page.changed()
        self.assertEqual(self.listed(), ["Game 4", "Game 3", "New"])
        self.assertEqual([self.page._row_widgets[i] is first[i] for i in (ids[0], *ids[2:])], [False, True, True])
        self.page._icon_changed(ids[3])
        self.assertIsNot(self.page._row_widgets[ids[3]], first[ids[3]])

    def test_an_open_menu_survives_a_refresh(self):
        self.add("history")
        self.win.show()
        self.win._show_history()
        row, = self.page._row_widgets.values()
        still_open = []

        def refresh():
            self.page.changed()
            QTimer.singleShot(50, look)

        def look():
            menu = QApplication.activePopupWidget()
            still_open.append(menu is not None)
            if menu:
                menu.close()
        QTimer.singleShot(50, refresh)
        row.contextMenuEvent(Mock(globalPos=lambda: self.win.mapToGlobal(QPoint(300, 200))))
        self.spin(lambda: still_open)
        self.assertEqual(still_open, [True])

    def test_off_screen_changes_wait_until_the_page_shows(self):
        self.win.show()
        self.win._show_library()
        with patch.object(pages, "history_rows", side_effect=AssertionError):
            self.page.changed()
        self.add("history")
        self.win._show_history()
        self.assertEqual(self.listed(), ["Demo"])

    def test_an_unreadable_database_is_not_an_empty_history(self):
        self.add("history")
        with patch.object(removal, "db_con", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.win._show_history()
        self.assertEqual(self.page._empty.findChildren(QLabel)[0].text(), "Couldn't read History")
        self.page.refresh()
        self.assertEqual(self.listed(), ["Demo"])
