"""Covers, heroes and icons, from the art window to the saved file."""
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
import time
from unittest.mock import Mock, patch

from PIL import Image
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QDialog, QLabel
import requests

from nago_launcher import (
    art_dialogs, art_store, art_workers, common, db, pages, removal, widgets,
)
from nago_launcher.art_dialogs import ArtPickerDialog
from nago_launcher.game_dialog import GameDialog
from nago_launcher.game_editor import artwork
from cases_dialog import DialogCase
from cases_quit import WindowCase

ART = common.ART_PATH
KINDS = art_store.KINDS
COLORS = {"red": (255, 0, 0), "blue": (0, 0, 255), "lime": (0, 255, 0)}


def picture(color, size=(600, 900), mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, "PNG")
    return out.getvalue()


class Reply:
    def __init__(self, content=b"", status=200, data=None):
        self.content, self.status_code, self._data = content, status, data
        self.text = "" if data is None else json.dumps(data)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        if self._data is None:
            raise requests.JSONDecodeError("no JSON", "", 0)
        return self._data


class ArtCase(DialogCase):
    MIDDLE = {"cover": (300, 450), "hero": (300, 450), "icon": (32, 32)}

    def setUp(self):
        super().setUp()
        for folder in (ART, widgets._HERO_CACHE_DIR):
            for f in folder.rglob("*"):
                if f.is_file():
                    f.unlink()
        self.gates, self.site = {}, {}
        for color in COLORS:
            self.site[color] = picture(color)

        def download(url, timeout=30):
            if url in self.gates:
                self.gates[url].wait(10)
            answer = self.site[url]
            if isinstance(answer, Exception):
                raise answer
            return Reply(answer)
        self.replace(art_store, "_img_get", download)
        self.messages = []
        art_store.events.message.connect(self.messages.append)
        self.addCleanup(art_store.events.message.disconnect, self.messages.append)
        self.addCleanup(self.release)
        self.page._initial_reload()

    def release(self):
        for gate in self.gates.values():
            gate.set()
        self.settle()

    def hold(self, *urls):
        """These downloads wait for release()."""
        self.gates = {url: threading.Event() for url in urls}

    def spin(self, done, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.processEvents()
            if done():
                return
            time.sleep(0.002)
        self.fail("timed out")

    def settle(self):
        self.spin(lambda: not any(isinstance(w, art_store.ArtJob)
                                  for w in art_store._NAGOThread._running))
        self.app.processEvents()

    def files(self):
        return sorted(str(f.relative_to(ART)) for f in ART.rglob("*") if f.is_file())

    def color(self, kind):
        r, g, b = Image.open(self.row()[f"{kind}_path"]).convert("RGB").getpixel(self.MIDDLE[kind])
        return next((name for name, c in COLORS.items()
                     if abs(r - c[0]) + abs(g - c[1]) + abs(b - c[2]) < 12), (r, g, b))

    def local(self, color="blue", size=(600, 900), name="mine.png", mode="RGB"):
        path = self.root / name
        path.write_bytes(picture(color, size, mode))
        return ("local", str(path))

    @staticmethod
    def every(choice):
        return {kind: choice for kind in KINDS}

    def answer_window(self, choice):
        return (patch.object(ArtPickerDialog, "exec", lambda _d: QDialog.DialogCode.Accepted),
                patch.object(ArtPickerDialog, "choice", lambda _d: choice))

    def pick(self, dialog, **choice):
        opened, answered = self.answer_window(choice)
        with opened, answered:
            dialog._open_art_picker()

    def right_click(self, **choice):
        opened, answered = self.answer_window(choice)
        with opened, answered:
            self.page.pick_cover(self.page._cards[1].game)

    def edit(self, change, save=True):
        """Edit through the card's own data, as a click on Edit does."""
        def interact(dialog):
            change(dialog)
            (dialog._save if save else dialog.reject)()
            return dialog.result()
        with patch.object(GameDialog, "exec", interact):
            self.page._edit_game(self.page._cards[1].game)
        return self.row()

    def add(self, change):
        """Add, up to handing the result over; returns the dialog's data."""
        d = GameDialog(self.config)
        d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
        exe = self.root / "New.exe"
        exe.touch()
        d.exe_input.setText(str(exe))
        d._install_dir_input.setText(str(self.root))
        d.name_input.setPlainText("New")
        change(d)
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        return d.result_data


class ChoiceTests(ArtCase):
    def test_saving_edit_before_the_download_ends_keeps_the_art(self):
        self.hold("red")
        self.edit(lambda d: self.pick(d, **self.every(("url", "red"))))
        self.assertFalse(any(self.row()[f"{k}_path"] for k in KINDS))
        self.release()
        self.assertEqual([self.color(k) for k in KINDS], ["red"] * 3)
        self.assertEqual([self.row()[f"{k}_src"] for k in KINDS], ["red"] * 3)
        self.assertEqual(self.files(), ["Demo_1.png", "heroes/Demo_1.jpg", "icons/Demo_1.png"])
        self.assertTrue(self.page._cards[1].game["cover_path"])

    def test_the_last_choice_wins_over_a_slow_download(self):
        for last, expected in ((("url", "blue"), "blue"), (self.local("lime"), "lime")):
            for way in ("edit", "right-click"):
                with self.subTest(last=last[0], way=way):
                    self.hold("red")
                    if way == "edit":
                        def change(d):
                            self.pick(d, **self.every(("url", "red")))
                            self.pick(d, **self.every(last))
                            self.spin(lambda: not d.art._jobs)
                            self.release()
                        self.edit(change)
                    else:
                        self.right_click(**self.every(("url", "red")))
                        self.right_click(**self.every(last))
                        self.spin(lambda: not art_store._jobs)
                        self.release()
                    self.assertEqual([self.color(k) for k in KINDS], [expected] * 3)
                    self.assertEqual(len(self.files()), 3)

    def test_remove_wins_over_a_slow_download(self):
        self.right_click(**self.every(("url", "blue")))
        self.settle()
        self.hold("red")

        def change(d):
            self.pick(d, **self.every(("url", "red")))
            self.pick(d, **self.every(("clear",)))
            self.release()
        row = self.edit(change)
        self.assertEqual([row[f"{k}_path"] for k in KINDS], ["", "-", ""])
        self.assertEqual(self.files(), [])

    def test_a_failed_download_changes_nothing(self):
        self.right_click(**self.every(("url", "blue")))
        self.settle()
        self.site["red"] = requests.ConnectionError("refused")
        with patch.object(artwork.NAGOMessageBox, "warning") as warn:
            def change(d):
                self.pick(d, **self.every(("url", "red")))
                self.settle()
            self.edit(change)
        self.assertEqual(warn.call_count, 3)
        self.assertEqual(warn.call_args.args[2], "The download failed. Check your connection.")
        self.right_click(**self.every(("url", "red")))
        self.settle()
        self.assertIn("Cover not saved. The download failed. Check your connection.", self.messages)
        self.assertEqual([self.color(k) for k in KINDS], ["blue"] * 3)
        self.assertEqual([self.row()[f"{k}_src"] for k in KINDS], ["blue"] * 3)

    def test_edit_knows_the_art_saved_since(self):
        self.right_click(**self.every(("url", "red")))
        self.settle()
        self.page.reload()
        self.right_click(**self.every(("url", "blue")))
        self.settle()
        with patch.object(art_dialogs, "ArtPickerDialog") as window:
            window.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self.edit(GameDialog._open_art_picker)
        self.assertEqual(window.call_args.kwargs["current_src"], self.every("blue"))

    def test_edit_sees_an_icon_it_saved_earlier_and_can_remove_it(self):
        self.edit(lambda d: self.pick(d, icon=("url", "red"), hero=("url", "red")))
        self.settle()
        seen = []
        self.edit(lambda d: seen.append(d._art_path("icon")))
        self.assertEqual(seen, [self.row()["icon_path"]])
        self.edit(lambda d: self.pick(d, icon=("clear",)))
        self.assertEqual(self.files(), ["heroes/Demo_1.jpg"])

    def test_a_pick_still_downloading_counts_as_current(self):
        self.hold("red")

        def change(d):
            self.pick(d, cover=("url", "red"))
            with patch.object(art_dialogs, "ArtPickerDialog") as window:
                window.return_value.exec.return_value = QDialog.DialogCode.Rejected
                d._open_art_picker()
            self.assertTrue(window.call_args.args[2]["cover"])
            self.assertEqual(window.call_args.kwargs["current_src"]["cover"], "red")
        self.edit(change, save=False)

    def test_add_saves_finished_and_unfinished_art(self):
        self.hold("red")

        def change(d):
            self.pick(d, cover=self.local("blue"), hero=("url", "red"), icon=("url", "red"))
            self.spin(lambda: "cover" not in d.art._jobs)
            d._banner.setFraming(1.5, 20.0, pos_x=30.0)
        data = self.add(change)
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES ('New','proton','x')")
        self.con.commit()
        data["art"].save(2, data["name"], data["art_framing"])
        self.assertEqual(self.files(), ["New_2.png"])
        self.release()
        self.assertEqual(self.files(), ["New_2.png", "heroes/New_2.jpg", "icons/New_2.png"])
        # The framing was for the cover behind it, not for the new hero.
        self.assertEqual(db.db_get_game(2)["banner_zoom"], 1.0)


class HeroTests(ArtCase):
    def setUp(self):
        super().setUp()
        self.config["sgdb_key"] = "key"
        self.replace(art_workers.SGDBWorker, "first_hero", lambda _w, _name, _appid: "lime")
        artwork.GameArtwork._hero_tried.clear()

    def test_the_first_hero_comes_by_itself_and_is_marked(self):
        self.edit(lambda d: (self.app.processEvents(), self.settle()))
        self.assertEqual((self.color("hero"), self.row()["hero_src"]), ("lime", "lime"))

    def test_a_removed_hero_stays_removed(self):
        for way in (lambda: self.right_click(hero=("clear",)),
                    lambda: self.edit(lambda d: self.pick(d, hero=("clear",)))):
            self.right_click(hero=("url", "red"))
            self.settle()
            way()
            self.assertEqual(self.row()["hero_path"], "-")
            artwork.GameArtwork._hero_tried.clear()
            self.edit(lambda d: (self.app.processEvents(), self.settle()))
            self.assertEqual(self.row()["hero_path"], "-")

    def test_an_automatic_hero_never_replaces_a_choice(self):
        self.hold("lime")

        def change(d):
            self.app.processEvents()
            self.pick(d, hero=("url", "red"))
            self.spin(lambda: not d.art._jobs)
        self.edit(change)
        self.release()
        self.assertEqual(self.color("hero"), "red")
        self.assertEqual(self.files(), ["heroes/Demo_1.jpg"])

    def test_a_new_hero_starts_with_fresh_framing(self):
        self.right_click(hero=("url", "red"))
        self.settle()
        self.edit(lambda d: d._banner.setFraming(2.5, 10.0, pos_x=90.0))
        self.assertEqual(self.row()["banner_zoom"], 2.5)
        self.right_click(hero=("url", "blue"))
        self.settle()
        row = self.row()
        self.assertEqual((row["banner_zoom"], row["banner_pos"], row["banner_pos_x"]), (1, 50, 50))

        def change(d):
            self.pick(d, hero=("url", "red"))
            self.settle()
            d._banner.setFraming(2.0, 40.0, pos_x=60.0)
        row = self.edit(change)
        self.assertEqual((row["banner_zoom"], row["banner_pos"], row["banner_pos_x"]), (2, 40, 60))


class PictureTests(ArtCase):
    def test_small_icons_fill_the_square(self):
        for size, box in (((16, 16), (0, 0, 64, 64)), ((32, 16), (0, 16, 64, 48)),
                          ((512, 512), (0, 0, 64, 64))):
            img, _ext = art_store.prepare("icon", picture("red", size))
            self.assertEqual((img.size, img.getbbox()), ((64, 64), box))

    def test_the_largest_size_in_an_ico_is_used(self):
        out = io.BytesIO()
        Image.new("RGBA", (64, 64), "blue").save(
            out, "ICO", sizes=[(16, 16), (64, 64)])
        img, _ext = art_store.prepare("icon", out.getvalue())
        self.assertEqual(img.getpixel((0, 0)), (0, 0, 255, 255))

    def test_see_through_heroes_hide_no_stray_colours(self):
        img, _ext = art_store.prepare("hero", picture((255, 0, 255, 0), (1920, 620), "RGBA"))
        self.assertEqual((img.mode, img.size), ("RGB", (1600, 517)))
        self.assertEqual(img.getpixel((5, 5)), art_store.HERO_BACK)

    def test_covers_keep_their_transparency_and_size(self):
        img, ext = art_store.prepare("cover", picture((255, 0, 0, 0), (600, 900), "RGBA"))
        self.assertEqual((img.mode, img.size, img.getpixel((0, 0))[3], ext), ("RGBA", (600, 900), 0, ".png"))

    def test_a_huge_cover_shows(self):
        self.right_click(cover=self.local("red", (7000, 10500)))
        self.spin(lambda: self.row()["cover_path"], 30)
        img = QImage(self.row()["cover_path"])
        self.assertEqual((img.width(), img.height()), (2000, 3000))
        # A wide one still fills the card's height.
        img, _ext = art_store.prepare("cover", picture("red", (9000, 4000)))
        self.assertEqual(img.size, (6750, 3000))

    def test_local_files_never_block_the_window(self):
        big = self.local("red", (4000, 6000))
        start = time.monotonic()
        self.right_click(cover=big, hero=big)
        self.assertLess(time.monotonic() - start, 0.5)
        self.settle()
        self.assertEqual((self.color("cover"), self.color("hero")), ("red", "red"))

    def test_plain_words_when_a_picture_fails(self):
        self.site["red"] = b"<html>oops"
        self.right_click(cover=("url", "red"), icon=("local", str(self.root / "gone.png")))
        self.settle()
        self.assertEqual(sorted(self.messages),
                         ["Cover not saved. That file isn't a picture NAGO can read.",
                          "Icon not saved. That file doesn't exist."])


class FileTests(ArtCase):
    def test_a_full_disk_keeps_the_old_art(self):
        self.right_click(**self.every(("url", "red")))
        self.settle()

        def full(_img, path, *_args, **_kw):
            Path(path).write_bytes(b"half")
            raise OSError(errno.ENOSPC, "No space left on device")
        with patch.object(Image.Image, "save", full):
            self.right_click(**self.every(("url", "blue")))
            self.settle()
        self.assertEqual([self.color(k) for k in KINDS], ["red"] * 3)
        self.assertEqual(len(self.files()), 3)
        self.assertIn("Cover not saved. The disk is full.", self.messages)

    def test_a_database_failure_keeps_the_old_art(self):
        self.right_click(cover=("url", "red"))
        self.settle()
        with patch.object(art_store.editor_data, "_update", side_effect=db.sqlite3.OperationalError):
            self.assertFalse(art_store.save_art(1, "cover", "", ""))
        self.assertEqual(self.color("cover"), "red")

    def test_removing_the_game_mid_download_leaves_nothing(self):
        self.hold("red")
        self.right_click(**self.every(("url", "red")))
        game = self.row()
        removal.remove_row(game)
        self.page._drop_entry(game)
        self.release()
        self.assertEqual(self.files(), [])
        self.assertEqual(self.messages, [])

    def test_cancelling_edit_leaves_nothing(self):
        self.hold("red")

        def change(d):
            self.pick(d, **self.every(("url", "red")))
            self.pick(d, cover=("url", "blue"))
            self.spin(lambda: "cover" not in d.art._jobs)
        self.edit(change, save=False)
        self.release()
        self.assertEqual(self.files(), [])

    def test_a_new_cover_after_a_rename_replaces_the_old_file(self):
        self.right_click(cover=("url", "red"))
        self.settle()
        self.edit(lambda d: d.name_input.setPlainText("Renamed"))
        self.edit(lambda d: self.pick(d, cover=("url", "blue")))
        self.settle()
        self.assertEqual((self.files(), self.color("cover")), (["Renamed_1.png"], "blue"))

    def test_a_file_outside_the_artwork_folder_is_never_deleted(self):
        own = Path(self.local("red")[1])
        self.con.execute("UPDATE games SET cover_path=?", (str(own),))
        self.con.commit()
        self.right_click(cover=("clear",))
        self.assertTrue(own.exists())
        self.assertEqual(self.row()["cover_path"], "")

    def test_banner_copies_go_with_the_cover(self):
        copies = lambda: list(widgets._HERO_CACHE_DIR.glob("*"))

        def big_cover():
            # Saved by an older NAGO, which didn't shrink covers.
            path = ART / "Demo_1.png"
            path.write_bytes(picture("red", (4500, 3000)))
            self.con.execute("UPDATE games SET cover_path=?", (str(path),))
            self.con.commit()

        def open_banner(_d):
            self.spin(lambda: any(f.suffix == ".png" for f in copies()))
        big_cover()
        self.edit(open_banner)
        self.right_click(cover=("url", "blue"))
        self.settle()
        self.assertEqual(copies(), [])
        big_cover()
        self.edit(open_banner)
        game = self.row()
        removal.remove_row(game)
        self.page._drop_entry(game)
        self.assertEqual((copies(), self.files()), ([], []))

    def test_startup_clears_unfinished_art_only(self):
        self.right_click(**self.every(("url", "red")))
        self.settle()
        kept = self.files()
        for name in ("Old_0.png", "heroes/Old_0.jpg", "icons/Old_0.png", "pending/abc.png"):
            (ART / name).parent.mkdir(exist_ok=True)
            (ART / name).touch()
        db.init_db()
        self.assertEqual(self.files(), kept)

    def test_history_icons(self):
        hid = removal.history_add(self.row(), remove=True)
        page = pages.HistoryPage()
        page.show()                 # off screen it only updates when shown
        self.addCleanup(page.close)
        page.refresh()

        def change(choice):
            opened, answered = self.answer_window({"icon": choice})
            with opened, answered:
                page._change_icon(page._rows[0])
        change(("url", "red"))
        self.settle()
        self.assertEqual((self.files(), Path(page._rows[0]["icon_path"]).name),
                         ([f"icons/history_{hid}.png"], f"history_{hid}.png"))
        change(("clear",))
        self.assertEqual((self.files(), page._rows[0]["icon_path"]), ([], ""))
        self.hold("red")
        change(("url", "red"))
        self.con.execute("DELETE FROM history")
        self.con.commit()
        self.release()
        self.assertEqual(self.files(), [])


class SearchTests(ArtCase):
    def setUp(self):
        super().setUp()
        self.asked, self.wait, self.answers = [], threading.Event(), {}
        self.wait.set()
        self.addCleanup(self.wait.set)

        def get(url, **_kw):
            path = url.split("/v2/")[1]
            self.asked.append(path)
            self.wait.wait(10)
            for part, answer in self.answers.items():
                if part in path:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            if path.startswith("search"):
                data = [{"id": 7, "name": name} for name in ("Demo", "Demo 2")]
            else:
                kind = path.split("/")[0]
                data = [{"url": f"{kind}{i}", "width": 600, "height": 900} for i in range(3)]
            return Reply(data={"success": True, "data": data})
        self.replace(art_workers, "_requests", lambda: Mock(
            get=get, utils=requests.utils, RequestException=requests.RequestException))
        self.replace(art_dialogs, "_img_session", lambda: Mock(
            get=lambda _url, timeout=None: Reply(picture("red", (60, 90)))))

    def window(self, name="Demo", current=None, **kw):
        dialog = ArtPickerDialog("key", name, current or {}, None, **kw)
        dialog.show()
        self.addCleanup(dialog.reject)
        return dialog

    def loaded(self, dialog):
        self.spin(lambda: self.asked and not dialog._workers)

    def test_names_with_a_slash_reach_the_search(self):
        dialog = self.window("Fate/stay night?")
        self.loaded(dialog)
        self.assertEqual(self.asked[0], "search/autocomplete/Fate%20stay%20night%3F")
        self.assertEqual(len(self.asked), 4)

    def test_what_went_wrong_is_said_plainly(self):
        missing = Reply(status=404, data={"success": False, "errors": ["Game not found"]})
        for answer, text in (
                (missing, "No games found on SteamGridDB."),
                (Reply(status=401, data={}), "Invalid SteamGridDB key. Check Settings."),
                (Reply(status=503), "SteamGridDB isn't working right now. Try again later."),
                (requests.ConnectionError("x"),
                 "Couldn't reach SteamGridDB. Check your connection.")):
            with self.subTest(text):
                self.answers = {"search": answer}
                dialog = self.window()
                self.loaded(dialog)
                self.assertEqual(dialog._status, text)
        self.answers = {"grids": missing}
        dialog = self.window()
        self.loaded(dialog)
        self.assertIn("No covers on SteamGridDB.",
                      [label.text() for label in dialog.col["cover"].findChildren(QLabel)])

    def test_closing_while_loading_does_not_wait(self):
        dialog = self.window()
        self.loaded(dialog)
        self.wait.clear()
        dialog._on_game_selected(1)
        start = time.monotonic()
        dialog.accept()
        self.assertLess(time.monotonic() - start, 0.5)

    def test_a_hero_removed_on_purpose_is_not_picked_again(self):
        dialog = self.window(removed=("hero",))
        self.loaded(dialog)
        self.assertEqual(dialog.choice(),
                         {"hero": None, "cover": ("url", "grids0"), "icon": ("url", "icons0")})
        dialog._choose("hero", ("url", "heroes1"))
        self.assertEqual(dialog.choice()["hero"], ("url", "heroes1"))

    def test_the_first_hero_prefers_the_steam_id_then_the_exact_name(self):
        worker = art_workers.SGDBWorker("key")
        self.assertEqual(worker.first_hero("Demo 2", "123"), "heroes0")
        self.assertEqual(self.asked, ["heroes/steam/123"])
        self.answers = {"steam": Reply(status=404, data={})}
        self.assertEqual(worker.first_hero("Demo 2", "123"), "heroes0")
        self.assertEqual(self.asked[-1], "heroes/game/7")


class AddGameTests(WindowCase):
    """Add Game in the real main window, downloading from a real web server."""

    def setUp(self):
        super().setUp()
        self.gate = gate = threading.Event()
        self.addCleanup(gate.set)

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/slow"):
                    gate.wait(10)
                missing = self.path == "/missing"
                body = b"" if missing else picture("red")
                self.send_response(404 if missing else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}"

    def spin(self, done):
        end = time.monotonic() + 10
        while not done():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.002)

    def test_art_reaches_the_new_game_even_when_it_lands_later(self):
        exe = self.root / "New.exe"
        exe.touch()

        def fill(d):
            d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
            d.exe_input.setText(str(exe))
            d._install_dir_input.setText(str(self.root))
            d.name_input.setPlainText("New")
            d.art.choose("icon", ("url", self.url + "/fast"))
            self.spin(lambda: not d.art._jobs)
            d.art.choose("cover", ("url", self.url + "/slow"))
            d.art.choose("hero", ("url", self.url + "/missing"))
            with patch.object(artwork, "NAGOMessageBox") as box:
                self.spin(lambda: "hero" not in d.art._jobs)
            self.assertEqual(box.warning.call_args.args[1:],
                             ("Hero error", "The site didn't send the picture. Try another one."))
            d._save()
            return d.result()
        with patch.object(GameDialog, "exec", fill):
            self.win._add_game()
        gid = self.connect().execute("SELECT id FROM games WHERE name='New'").fetchone()[0]
        row = db.db_get_game(gid)
        self.assertEqual((row["cover_path"] or "", Path(row["icon_path"]).name), ("", f"New_{gid}.png"))
        card = self.win.library_page._cards[gid]
        self.gate.set()
        self.spin(lambda: card.game["cover_path"])
        self.assertTrue(Path(card.game["cover_path"]).is_file())
        self.assertEqual(self.win.status_lbl.text().strip(), "Cover saved")
        self.win.resize(1200, 800)
        self.win.show()
        self.win.library_page._update_thumbnails(force=True)
        self.spin(lambda: card._has_cover)
        self.assertEqual(list(art_store.PENDING.glob("*")), [])
