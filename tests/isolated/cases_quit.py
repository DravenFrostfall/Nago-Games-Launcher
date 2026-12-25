"""Quitting with something running, the tray, startup with damaged settings
and the small recoveries around them."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtTest import QTest

from nago_launcher import config, db, display, gog, install_detect, instance, launch, main_window
from nago_launcher import processes, removal, run_in_prefix, threads
from nago_launcher.lifecycle import monitor
from nago_launcher.logs import _NAGOLog
from nago_launcher.widgets_base import NAGOMessageBox
from profile_case import DesktopCase, ProfileCase


def wait_for(check, seconds=5):
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return check()


class WindowCase(DesktopCase):
    def setUp(self):
        super().setUp()
        con = self.connect()
        con.execute("INSERT INTO games(name,exe_path) VALUES ('Game','/g')")
        con.execute("INSERT INTO games(name,exe_path,is_tool) VALUES ('Mod Manager','/t',1)")
        con.commit()
        self.replace(display, "_HDR_HOLDERS", {})
        self.replace(main_window, "_HDR_HOLDERS", display._HDR_HOLDERS)
        self.sweep = self.replace(main_window, "sweep_orphan_comets")
        self.win = main_window.MainWindow()
        self.addCleanup(self.win.deleteLater)
        self.addCleanup(QTest.qWait, 80)     # queued window and Settings work runs first
        for page in (self.win.library_page, self.win.tools_page):
            page._initial_reload()
            page.lifecycle._hdr_games = display._HDR_HOLDERS
        self.box = self.replace(main_window, "NAGOMessageBox")
        self.box.return_value.result_label.return_value = "Quit Anyway"
        self.tray = self.replace(main_window.QSystemTrayIcon, "isSystemTrayAvailable",
                                 return_value=True)

    def running(self, page, gid, proc=None):
        page.lifecycle._running_games[gid] = (proc or Mock(pid=os.getpid()), "", False)

    def close(self):
        event = QCloseEvent()
        self.win.closeEvent(event)
        return event.isAccepted()


class InstanceTests(DesktopCase):
    """Opening NAGO while it is open, or while the last one is closing."""
    def setUp(self):
        super().setUp()
        self.replace(instance, "NAME", f"\0nago-test-{os.getpid()}-{id(self)}")

    def test_second_start_passes_the_desktop_token_and_ends(self):
        from nago_launcher.app import _RaiseSignalEmitter
        first = _RaiseSignalEmitter(instance.claim())
        self.addCleanup(first.stop)
        first.listen()
        asked, ended = [], []
        first.raise_window.connect(asked.append)

        def second():
            try:
                instance.claim().close()
            except SystemExit as end:
                ended.append(end.code)
        with patch.dict(os.environ, {"XDG_ACTIVATION_TOKEN": "kwin-7"}):
            other = threading.Thread(target=second)
            other.start()
            wait = time.monotonic() + 5
            while other.is_alive() and time.monotonic() < wait:
                QTest.qWait(10)
        other.join(1)
        self.assertEqual((asked, ended), (["kwin-7"], [0]))

    def test_a_closing_nago_hands_the_lock_over(self):
        first = instance.claim()
        got = []
        other = threading.Thread(target=lambda: got.append(instance.claim()))
        other.start()
        time.sleep(0.1)         # it has asked by now, and nobody answers
        first.close()
        other.join(5)
        self.assertEqual(len(got), 1)
        got[0].close()

    def test_an_older_nago_without_an_answer_is_not_started_twice(self):
        first = instance.claim()
        self.addCleanup(first.close)

        def old():
            while True:
                try:
                    conn, _ = first.accept()
                except OSError:
                    return
                with conn:
                    heard.append(conn.recv(16).strip())
        heard = []
        first.settimeout(2)
        threading.Thread(target=old, daemon=True).start()
        with self.assertRaises(SystemExit):
            instance.claim()
        self.assertEqual(heard[0], b"raise")

    def test_the_check_comes_before_anything_big_is_loaded(self):
        code = ("import sys, nago_launcher.instance\n"
                "print([m for m in sys.modules if m.startswith('PyQt6')])")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=Path(instance.__file__).parents[1], check=True)
        self.assertEqual(out.stdout.strip(), "[]")


class PrefixOutputTests(ProfileCase):
    def setUp(self):
        super().setUp()
        with_tools = patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})      # for sleep
        with_tools.start()
        self.addCleanup(with_tools.stop)

    def test_output_and_exit_code_arrive_also_from_a_child_left_behind(self):
        lines, procs = [], []
        code = run_in_prefix.run_logged(
            ["/bin/sh", "-c", "echo one; (sleep .3; echo two) & exit 3"],
            env=dict(os.environ), on_line=lines.append, on_proc=procs.append)
        self.assertEqual((code, lines), (3, ["one", "two"]))
        self.assertEqual(len(procs), 1)
        with self.assertRaises(OSError):
            run_in_prefix.run_logged(["/no/such/program"], env={}, on_line=lines.append)

    def test_a_program_outlives_the_nago_that_started_it(self):
        done = self.root / "done"
        script = f"for i in 1 2 3 4 5 6; do echo $i; sleep .1; done; echo ok > '{done}'"
        code = ("import os, sys, threading\n"
                "from nago_launcher.run_in_prefix import run_logged\n"
                "run_logged(['/bin/sh', '-c', sys.argv[1]], env=dict(os.environ),\n"
                "           on_line=lambda line: os._exit(7))")
        gone = subprocess.run([sys.executable, "-c", code, script], timeout=20,
                              cwd=Path(instance.__file__).parents[1], capture_output=True)
        self.assertEqual(gone.returncode, 7, gone.stderr)
        self.assertFalse(done.exists())
        self.assertTrue(wait_for(done.exists))


class ThemeSwitchTests(WindowCase):
    def test_the_eye_icon_looks_the_same_after_a_theme_switch(self):
        from nago_launcher import theme
        self.win.show()
        eye = self.win._show_hidden_btn
        for checked in (False, True):
            eye.setChecked(checked)
            for name in ("light", "midnight", "paper", "dark"):
                with self.subTest(theme=name, checked=checked):
                    cfg = dict(self.win.config, theme=name)
                    theme._apply_stylesheet(self.app, cfg)
                    self.win._repaint_icon()
                    after = eye.icon().pixmap(20, 20).toImage()
                    self.win._sync_topbar_hidden(self.win._active_grid())
                    self.assertEqual(after, eye.icon().pixmap(20, 20).toImage())

    def test_icons_on_accent_buttons_follow_the_accent(self):
        """The normal icon colour is dark on blue in Light and Paper."""
        import re
        for path in Path(main_window.__file__).parent.rglob("*.py"):
            source = path.read_text()
            for button in re.findall(r'([\w.]+)\.setObjectName\("primary"\)', source):
                # The last icon set before the name: `ok` is used more than once per file.
                before = source[:source.index(f'{button}.setObjectName("primary")')]
                icons = re.findall(rf"(?<![\w.]){re.escape(button)}\.setIcon\((.*)\)", before)
                if icons and "ph_icon" in icons[-1]:
                    with self.subTest(file=path.name, button=button):
                        self.assertIn("ON_ACCENT", icons[-1])


class MessageOwnerTests(WindowCase):
    def owner(self, parent=None):
        box = NAGOMessageBox("warning", "Launch Error", "Text", parent)
        self.addCleanup(box.deleteLater)
        return box.parent()

    def test_a_message_without_a_parent_belongs_to_the_open_window(self):
        # A window with no owner opens on whichever monitor the desktop picks.
        self.assertIsNone(self.owner())          # NAGO isn't open yet, or in the tray
        self.win.show()
        self.assertIs(self.owner(), self.win)
        self.assertIs(self.owner(self.win.library_page), self.win.library_page)
        dialog = NAGOMessageBox("warning", "Edit Game", "Text", self.win)
        self.addCleanup(dialog.deleteLater)
        dialog.setModal(True)
        dialog.show()
        self.assertIs(self.owner(), dialog)
        dialog.hide()
        self.win.hide()
        self.assertIsNone(self.owner())


class QuitTests(WindowCase):
    def test_running_utility_asks_before_quitting(self):
        self.win.show()
        self.running(self.win.tools_page, 2)
        self.box.return_value.result_label.return_value = "Cancel"
        self.assertFalse(self.close())
        self.assertIn("Mod Manager", self.box.call_args.args[2])
        self.assertFalse(self.win._tray.isVisible())

    def save_job(self):
        from nago_launcher import backup_ui
        gate = threading.Event()
        self.addCleanup(gate.set)

        def job():
            gate.wait(5)
        job.writes_saves = True
        backup_ui.run_job(job)
        return gate

    def test_quitting_waits_for_a_save_job(self):
        self.win.show()
        gate = self.save_job()
        self.assertFalse(self.close())
        self.assertTrue(self.win.isHidden())
        self.assertFalse(self.app.quitOnLastWindowClosed())
        closed = self.replace(self.win, "close")
        QTest.qWait(250)
        closed.assert_not_called()
        gate.set()
        QTest.qWait(400)
        closed.assert_called_once()
        self.assertTrue(self.app.quitOnLastWindowClosed())
        self.assertTrue(self.close())
        self.box.assert_not_called()

    def test_quitting_a_hidden_window_ends_the_app(self):
        from PyQt6.QtCore import QTimer
        for saving in (False, True):
            with self.subTest(saving=saving):
                self.win.show()
                self.win.hide()
                if saving:
                    QTimer.singleShot(300, self.save_job().set)
                QTimer.singleShot(0, self.win._tray_quit)
                stuck = QTimer(self.win, singleShot=True)
                stuck.timeout.connect(lambda: self.app.exit(9))
                stuck.start(5000)
                self.assertEqual(self.app.exec(), 0)
                stuck.stop()

    def test_a_system_signal_saves_and_quits_without_asking(self):
        from nago_launcher import app
        from PyQt6.QtCore import QTimer
        page = self.win.library_page
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.addCleanup(signal.set_wakeup_fd, -1)
        kept = app._quit_on_signals(self.win)
        self.replace(self.win, "_force_quit", False)
        self.win.config["tray_on_close"] = True
        self.win.show()
        self.running(page, 1)
        page.lifecycle._session_starts[1] = time.monotonic() - 125
        QTimer.singleShot(50, lambda: os.kill(os.getpid(), signal.SIGTERM))
        stuck = QTimer(self.win, singleShot=True)
        stuck.timeout.connect(lambda: self.app.exit(9))
        stuck.start(5000)
        self.assertEqual(self.app.exec(), 0)
        stuck.stop()
        self.box.assert_not_called()
        self.assertEqual(self.connect().execute(
            "SELECT playtime_minutes FROM games WHERE id=1").fetchone()[0], 2)
        self.assertIn("window", json.loads(config.CFG_PATH.read_text()))
        for end in kept[:2]:
            end.close()

    def test_a_second_signal_does_not_cut_a_save_job_short(self):
        self.win.show()
        gate = self.save_job()
        closed = self.replace(self.win, "close", side_effect=self.win.close)
        self.win.quit_from_signal()
        self.win.quit_from_signal()
        closed.assert_called_once()
        gate.set()
        QTest.qWait(300)

    def test_page_is_written_once_at_quit_and_nothing_when_unchanged(self):
        written = self.replace(config, "_write_locked", side_effect=config._write_locked)
        replaced = self.replace(config.os, "replace", side_effect=os.replace)
        self.win._show_history()
        self.win._show_tools()
        written.assert_not_called()
        self.assertTrue(self.close())
        self.assertEqual(json.loads(config.CFG_PATH.read_text())["last_view"], "tools")
        before = replaced.call_count
        self.win._force_quit = False
        self.assertTrue(self.close())
        self.assertEqual(replaced.call_count, before)
        config.CFG_PATH.unlink()
        self.assertTrue(self.close())
        self.assertTrue(config.CFG_PATH.exists())

    def test_an_installer_in_a_prefix_asks_before_quitting(self):
        from nago_launcher.run_in_prefix import _RunInPrefixWorker
        worker = _RunInPrefixWorker("/bin/true", "/games/setup.exe", {}, "/")
        self.addCleanup(threads._NAGOThread._running.discard, worker)
        threads._NAGOThread._running.add(worker)
        self.win.show()
        self.box.return_value.result_label.return_value = "Cancel"
        self.assertFalse(self.close())
        self.assertIn("setup.exe", self.box.call_args.args[2])
        self.assertNotIn("Playtime", self.box.call_args.args[2])
        self.box.return_value.result_label.return_value = "Quit Anyway"
        self.assertTrue(self.close())

    def test_quitting_waits_for_a_removal_and_its_question(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        threads.FinishThread(lambda: gate.wait(5)).start()
        self.win.show()
        self.assertFalse(self.close())
        self.assertTrue(self.win.isHidden())
        closed = self.replace(self.win, "close")
        question = NAGOMessageBox("question", "Trash Unavailable", "Delete?", None)
        self.addCleanup(question.deleteLater)
        question.setModal(True)
        question.show()
        gate.set()
        QTest.qWait(500)
        closed.assert_not_called()
        question.hide()
        QTest.qWait(500)
        closed.assert_called_once()
        self.assertFalse(threads.quit_must_wait())

    def test_a_stalled_request_does_not_hold_up_the_quit(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        heard = []

        class Slow(threads._NAGOThread):
            done = pyqtSignal()

            def run(self):
                gate.wait(5)
                self.done.emit()
        worker = Slow()
        worker.done.connect(lambda: heard.append(1))
        worker.start()
        self.win.show()
        started = time.monotonic()
        self.assertTrue(self.close())
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertTrue(worker.isRunning())         # left alone, not killed
        gate.set()
        self.assertTrue(worker.wait(3000))
        QTest.qWait(30)
        self.assertEqual(heard, [])

    def test_opening_nago_again_calls_off_the_quit(self):
        self.win.show()
        gate = self.save_job()
        self.assertFalse(self.close())
        closed = self.replace(self.win, "close")
        self.win._raise_window()
        gate.set()
        QTest.qWait(400)
        closed.assert_not_called()
        self.assertTrue(self.win.isVisible())
        self.assertFalse(self.win._force_quit)

    def test_interrupted_restore_is_offered_at_startup(self):
        from nago_launcher import save_safety
        self.replace(save_safety, "NAGO_SAVE_BACKUPS", self.root / "gamesaves")
        save = self.root / "save"
        trash = self.replace(main_window, "_trash_only", return_value="")
        for answer, text in (("Keep as is", "half"), ("", "half"), ("Put back", "before")):
            work = self.root / "gamesaves" / "recovery" / "x"
            work.mkdir(parents=True, exist_ok=True)
            (work / "0").write_text("before")
            (work / "files.json").write_text(json.dumps({str(save): "0"}))
            save.write_text("half")
            trash.reset_mock()
            # A dismissed box still reports its default button.
            self.box.return_value.exec.return_value = bool(answer)
            self.box.return_value.result_label.return_value = answer or "Put back"
            self.win.offer_interrupted_restores()
            self.assertEqual(save.read_text(), text)
            self.assertEqual(trash.called, answer == "Keep as is")
            self.assertEqual(work.exists(), answer != "Put back")

    def test_quit_lets_comet_sync_before_the_sweep(self):
        """The sweep used to kill comet in the middle of its achievement upload."""
        done = self.root / "synced"
        comet = subprocess.Popen(
            [sys.executable, "-c",
             "import signal,sys,time,pathlib\n"
             "def stop(*a): time.sleep(.3); pathlib.Path(sys.argv[1]).touch(); sys.exit()\n"
             "signal.signal(signal.SIGINT, stop)\nprint('up', flush=True)\ntime.sleep(30)", str(done)],
            stdout=subprocess.PIPE)
        self.addCleanup(comet.stdout.close)
        self.addCleanup(comet.kill)
        comet.stdout.readline()
        self.win.library_page.lifecycle._comet_procs[1] = comet
        started = time.monotonic()
        self.assertTrue(self.close())
        self.assertLess(time.monotonic() - started, 0.4)      # closing never waits
        self.sweep.assert_not_called()
        self.win.finish_comets()
        self.assertTrue(done.exists())
        self.sweep.assert_called_once()

    def test_display_goes_back_to_sdr_after_the_game_not_at_quit(self):
        game = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        restored = self.root / "sdr"
        display._HDR_HOLDERS[1] = f"touch '{restored}'"
        self.running(self.win.library_page, 1, game)
        with patch.dict(os.environ, PATH="/usr/bin:/bin"):
            self.assertTrue(self.close())
        self.assertIn("SDR", self.box.call_args.args[2])
        self.assertEqual(display._HDR_HOLDERS, {})
        time.sleep(0.5)
        self.assertFalse(restored.exists())
        game.kill()
        game.wait()
        self.assertTrue(wait_for(restored.exists))

    def test_hdr_without_a_live_game_is_restored_right_away(self):
        restored = self.root / "sdr"
        display._HDR_HOLDERS[1] = f"touch '{restored}'"
        with patch.dict(os.environ, PATH="/usr/bin:/bin"):
            monitor.hand_over_hdr([self.win.library_page.lifecycle])
        self.assertTrue(wait_for(restored.exists))

    def test_nothing_to_restore_starts_nothing(self):
        display._HDR_HOLDERS[1] = ""
        with patch.object(monitor.subprocess, "Popen") as spawn:
            monitor.hand_over_hdr([self.win.library_page.lifecycle])
        spawn.assert_not_called()

    def test_steam_and_confirmed_game_processes_count_as_the_session(self):
        sessions = self.win.library_page.lifecycle
        self.running(self.win.library_page, 1, Mock(pid=10))
        sessions._windows[1] = SimpleNamespace(targets=((11, 5),), stop=threading.Event())
        self.addCleanup(sessions._windows.clear)
        sessions._steam_watched["70"] = (3, "", 0)
        sessions._steam_pids["70"] = {12, 13}
        self.assertEqual(sessions._session_pids(1), {10, 11})
        self.assertEqual(sessions._session_pids(3), {12, 13})


class TrayTests(WindowCase):
    def test_window_comes_back_maximized(self):
        self.win.showMaximized()
        QTest.qWait(20)
        for hide in (self.win.hide, self.win.showMinimized):
            hide()
            self.win._raise_window()
            QTest.qWait(20)
            self.assertTrue(self.win.isVisible())
            self.assertTrue(self.win.isMaximized())
            self.assertFalse(self.win.isMinimized())
        self.win.showNormal()
        self.win.hide()
        self.win._tray_restore()
        self.assertFalse(self.win.isMaximized())

    def test_close_to_tray_quits_where_there_is_no_tray(self):
        self.win.config["tray_on_close"] = True
        self.win.show()
        self.assertFalse(self.close())
        self.assertTrue(self.win.isHidden())
        self.win._tray_restore()
        self.tray.return_value = False
        self.running(self.win.library_page, 1)
        self.assertTrue(self.close())
        self.assertIn("Game", self.box.call_args.args[2])    # and asks first

    def test_hide_on_launch_minimizes_where_there_is_no_tray(self):
        self.win.config.update(tray_on_game_run=True, tray_show_on_exit=True)
        self.win.show()
        self.tray.return_value = False
        self.win._on_game_launched("")
        self.assertFalse(self.win.isHidden())
        self.assertTrue(self.win.isMinimized())
        self.win._maybe_show_after_game()
        self.assertFalse(self.win.isMinimized())


class ControllersOffTests(WindowCase):
    def setUp(self):
        super().setUp()
        self.off = self.replace(main_window.controllers, "turn_off_in_background")

    def exited(self, page, on=True):
        self.off.reset_mock()
        self.win.config["controllers_off_on_exit"] = on
        page.game_exited.emit(1)
        QTest.qWait(20)
        return self.off.called

    def test_only_after_the_last_game_and_only_when_switched_on(self):
        library, tools = self.win.library_page, self.win.tools_page
        self.assertFalse(config.DEFAULTS["controllers_off_on_exit"])
        self.assertFalse(self.exited(library, on=False))
        self.assertTrue(self.exited(library))
        self.assertFalse(self.exited(tools))
        self.running(tools, 2)                          # an open utility changes nothing
        self.assertTrue(self.exited(library))
        library.lifecycle._launching_games.add(3)       # switching to another game
        self.assertFalse(self.exited(library))
        library.lifecycle._launching_games.clear()
        self.running(library, 3)
        self.assertFalse(self.exited(library))


class BluetoothTests(ProfileCase):
    def test_only_connected_controllers_are_disconnected(self):
        from nago_launcher import controllers
        devices = {
            "dev_1": dict(Icon="input-gaming", Alias="Xbox", Connected=True),
            "dev_2": dict(Icon="input-gaming", Alias="Old pad", Connected=False),
            "dev_3": dict(Icon="audio-headset", Address="AA", Connected=True),
            "dev_4": dict(Icon="input-keyboard", Address="AA", Connected=True),
            "dev_5": dict(Address="AA", Alias="Pad without an icon", Connected=True),
            "dev_6": dict(Address="BB", Alias="Unknown", Connected=True),
            "dev_7": dict(Icon="input-gaming", Alias="Fails", Connected=True)}
        dropped = []

        def call(path, iface, method, *args):
            name = path.rsplit("/", 1)[1]
            if method == "Introspect":
                return "".join(f'<node name="{n}"/>' for n in
                               (["hci0"] if name == "bluez" else ["other", *devices]))
            if method == "GetAll":
                return devices[name]
            self.assertEqual(method, "Disconnect")
            dropped.append(name)
            if name == "dev_7":
                raise OSError("busy")
        self.replace(controllers, "_call", side_effect=call)
        self.replace(controllers, "_gamepad_addresses", return_value={"AA"})
        self.assertEqual(controllers.turn_off(), ["Xbox", "Pad without an icon"])
        self.assertEqual(dropped, ["dev_1", "dev_5", "dev_7"])

    def test_no_bluetooth_is_only_logged(self):
        from nago_launcher import controllers
        self.replace(controllers, "_call", side_effect=OSError("no service"))
        controllers.turn_off_in_background()
        self.assertTrue(wait_for(lambda: "Bluetooth not available" in _NAGOLog.session_text()))


class DamagedSettingsTests(ProfileCase):
    def test_unreadable_settings_are_kept_and_nago_starts(self):
        for raw in (b"", b'{"theme":', b"[]", b"\xff\xfe\x00"):
            with self.subTest(raw=raw):
                self.replace(config, "_config_cache", None)
                config.CFG_PATH.write_bytes(raw)
                kept = config.set_aside_damaged()
                self.assertEqual(kept.read_bytes(), raw)
                self.assertFalse(config.CFG_PATH.exists())
                self.assertEqual(config.get_setting("theme"), "dark")
                config.merge_save_config({"theme": "light"})
                self.assertEqual(json.loads(config.CFG_PATH.read_text())["theme"], "light")

    def test_good_or_missing_settings_stay(self):
        self.assertIsNone(config.set_aside_damaged())
        self.replace(config, "_config_cache", None)
        config.CFG_PATH.write_text('{"theme": "light"}')
        self.assertIsNone(config.set_aside_damaged())
        self.assertEqual(config.get_setting("theme"), "light")


class SteamAccountTests(ProfileCase):
    def accounts(self, text):
        self.replace(db.Path, "home", return_value=self.root)
        self.replace(db, "XDG_DATA", self.root / "none")
        vdf = self.root / ".steam/steam/config/loginusers.vdf"
        vdf.parent.mkdir(parents=True)
        vdf.write_text(text)
        return db._get_local_steam_userid()

    USER = '\t"%s"\n\t{\n\t\t"PersonaName"\t\t"%s"\n\t\t"%s"\t\t"%d"\n\t\t"Timestamp"\t\t"%d"\n\t}\n'

    def test_active_account_wins_over_the_last_in_the_file(self):
        text = '"users"\n{\n' + self.USER % ("76561190000000001", "A } 1", "MostRecent", 1, 5) \
            + self.USER % ("76561190000000002", "1", "MostRecent", 0, 9) + "}\n"
        self.assertEqual(self.accounts(text), "76561190000000001")

    def test_without_an_active_account_the_latest_sign_in_is_used(self):
        text = '"users"\n{\n' + self.USER % ("76561190000000001", "A", "mostrecent", 0, 9) \
            + self.USER % ("76561190000000002", "B", "mostrecent", 0, 5) + "}\n"
        self.assertEqual(self.accounts(text), "76561190000000001")

    def test_failed_request_does_not_log_the_key(self):
        self.replace(db, "_get_local_steam_userid", return_value="76561190000000001")
        web = self.replace(db, "_requests").return_value
        web.get.side_effect = OSError("403 for url: https://api/x?key=TOPSECRET&steamid=76561190000000001&format=json")
        self.assertEqual(db.steam_bulk_playtime_fetch("TOPSECRET"), {})
        self.assertEqual(db.steam_playtime_for_appid("70", "TOPSECRET"), 0)
        text = _NAGOLog.session_text()
        self.assertIn("steamid=[redacted]&format=json", text)
        self.assertNotIn("TOPSECRET", text)
        self.assertNotIn("76561190000000001", text)


class PlaytimeRetryTests(WindowCase):
    def test_final_minutes_survive_a_locked_database(self):
        sessions = self.win.library_page.lifecycle
        sessions._session_starts[1] = time.monotonic() - 300
        with patch.object(monitor, "db_con", side_effect=sqlite3.OperationalError("locked")):
            sessions._flush_playtime(1, final=True)
            sessions._save_unsaved_playtime()
        self.assertEqual(db.db_get_game(1)["playtime_minutes"] or 0, 0)
        sessions._save_unsaved_playtime()
        sessions._save_unsaved_playtime()
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 5)
        self.assertEqual(db.db_get_game(1)["last_session_minutes"], 5)


class SmallFixes(DesktopCase):
    def test_hook_timeout_stops_what_the_hook_started(self):
        pid_file = self.root / "pid"
        with patch.dict(os.environ, PATH="/usr/bin:/bin"):
            with self.assertRaises(subprocess.TimeoutExpired):
                launch._run_hook(f"sleep 30 & echo $! > '{pid_file}'; wait", timeout=0.5)
            pid = pid_file.read_text().strip()

            def gone():
                try:
                    return " Z " in Path(f"/proc/{pid}/stat").read_text()
                except OSError:
                    return True
            self.assertTrue(wait_for(gone))
            with self.assertRaises(subprocess.CalledProcessError):
                launch._run_hook("exit 3", timeout=5)
            launch._run_hook("true", timeout=5)

    def test_permanent_delete_works_before_python_3_12(self):
        real = removal.shutil.rmtree
        self.replace(removal, "_unsafe_delete_target", return_value="")
        folder = self.root / "locked"
        folder.mkdir()
        (folder / "file").write_text("x")
        folder.chmod(0o500)
        self.addCleanup(lambda: folder.exists() and folder.chmod(0o700))

        def old_rmtree(path, ignore_errors=False, onerror=None):
            return real(path, ignore_errors, onerror)
        with patch.object(removal, "sys", SimpleNamespace(version_info=(3, 10))), \
             patch.object(removal.shutil, "rmtree", old_rmtree):
            self.assertTrue(removal._rmtree_checked(folder))
        self.assertFalse(folder.exists())

    def test_gog_info_with_a_byte_order_mark(self):
        (self.root / "g.exe").touch()
        (self.root / "goggame-1.info").write_text(json.dumps(
            {"gameId": "1", "rootGameId": "1", "name": "Real Name",
             "playTasks": [{"type": "FileTask", "isPrimary": True, "path": "g.exe"}]}),
            encoding="utf-8-sig")
        self.assertEqual(install_detect._resolve_gog_info(str(self.root)),
                         (str(self.root / "g.exe"), "Real Name"))

    def test_gog_login_is_private_and_a_failed_save_keeps_the_old_one(self):
        creds = self.root / "comet" / "credentials.json"
        self.replace(gog, "COMET_CREDS", creds)
        gog._gog_write_creds({"refresh_token": "a"})
        self.assertEqual(creds.stat().st_mode & 0o777, 0o600)
        with patch.object(gog.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                gog._gog_write_creds({"refresh_token": "b"})
        self.assertEqual(json.loads(creds.read_text())["refresh_token"], "a")
        self.assertEqual(list(creds.parent.iterdir()), [creds])

    def test_steam_shader_processing_counts_as_starting(self):
        for pid, cmd in ((1, b"/s/fossilize_replay\0/l/steamapps/shadercache/70/x.foz\0"),
                         (2, b"/bin/ls\0/l/steamapps/shadercache/80/\0")):
            (self.root / str(pid)).mkdir()
            (self.root / str(pid) / "cmdline").write_bytes(cmd)
        self.assertTrue(processes._steam_shaders_busy("70", self.root))
        self.assertFalse(processes._steam_shaders_busy("7", self.root))
        self.assertFalse(processes._steam_shaders_busy("80", self.root))

    def test_sweep_spares_the_comet_of_a_nago_that_is_still_closing(self):
        tool = self.root / "comet"
        tool.write_bytes(Path("/bin/sh").resolve().read_bytes())
        tool.chmod(0o700)
        self.replace(gog, "COMET_BIN", tool)
        script = self.root / "nago.py"
        script.write_text("import subprocess, sys\n"
                          "p = subprocess.Popen([sys.argv[1], '-c', 'read line'], stdin=subprocess.PIPE)\n"
                          "print(p.pid, flush=True)\ninput()\np.kill()\np.wait()\n")
        other = subprocess.Popen([sys.executable, str(script), str(tool)], text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(other.stdout.close)
        self.addCleanup(other.kill)
        pid = int(other.stdout.readline())
        self.assertTrue(wait_for(lambda: gog._runs(pid, tool.resolve())))
        self.assertEqual(gog.sweep_orphan_comets(), 0)
        started = time.monotonic()
        gog._wait_for_closing_nago(0.3)             # still there: gives up in the end
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        other.communicate("\n", timeout=5)
        started = time.monotonic()
        gog._wait_for_closing_nago()
        self.assertLess(time.monotonic() - started, 1)

    def test_sweep_stops_an_orphan_gently_and_without_a_fixed_wait(self):
        tool = self.root / "comet"
        # A shell waiting for input. Not `sleep`: Ubuntu's checks its own name.
        tool.write_bytes(Path("/bin/sh").resolve().read_bytes())
        tool.chmod(0o700)
        self.replace(gog, "COMET_BIN", tool)
        orphan = subprocess.Popen([str(tool), "-c", "read line"], stdin=subprocess.PIPE)
        self.addCleanup(orphan.stdin.close)
        threading.Thread(target=orphan.wait, daemon=True).start()
        self.addCleanup(orphan.kill)
        started = time.monotonic()
        self.assertEqual(gog.sweep_orphan_comets(), 1)
        self.assertLess(time.monotonic() - started, 2)
        self.assertTrue(wait_for(lambda: orphan.returncode is not None))
        self.assertEqual(orphan.returncode, -signal.SIGINT)
