"""Store launchers that open and close with NAGO."""
import os
import subprocess
import sys
import time
from unittest.mock import Mock, patch

from PyQt6.QtGui import QCloseEvent

from nago_launcher import config, launch, launch_build, main_window, optiscaler, runners, wine_reg
from nago_launcher.game_dialog import GameDialog
from nago_launcher.lifecycle import auto_open, windows
from nago_launcher.library_page import LibraryPage
from cases_windows_sessions import CLIENT, GAME, SessionCase
from profile_case import DesktopCase

LAUNCHER = "drive_c/Program Files/Rockstar Games/Launcher/Launcher.exe"


class RestartTests(SessionCase):
    """RDR2 closes and comes back during Rockstar sign-in. With the launcher
    already open, our runner is gone by then."""

    def setUp(self):
        super().setUp()
        self.clock = 0
        self.replace(windows.time, "monotonic", side_effect=lambda: self.clock)
        self.session = windows.WindowsSession(self.game, self.root, [CLIENT], self.proc)
        self.host._windows[1] = self.session

    def at(self, now, rows, code=None):
        self.clock = now
        self.observe(now, rows, code)

    def test_game_started_again_by_the_open_launcher_is_one_session(self):
        self.at(3, [CLIENT, GAME])
        self.at(12, [CLIENT], 0)
        self.at(30, [CLIENT], 0)
        self.finish.assert_not_called()
        self.assertTrue(self.host.busy(1))
        self.at(32, [CLIENT, (41, GAME[1])], 0)
        self.at(4000, [CLIENT, (41, GAME[1])], 0)
        self.finish.assert_not_called()
        self.at(4002, [CLIENT], 0)          # the real exit ends it at once
        self.finish.assert_called_once_with(1, "post", True, 0)

    def test_wait_ends_when_the_game_does_not_return(self):
        self.at(3, [CLIENT, GAME])
        self.at(12, [CLIENT], 0)
        self.at(12 + windows.RESTART_WAIT_S - 1, [CLIENT], 0)
        self.finish.assert_not_called()
        self.at(12 + windows.RESTART_WAIT_S, [CLIENT], 0)
        self.finish.assert_called_once()

    def test_no_wait_after_a_real_session_or_without_the_launcher(self):
        self.at(3, [CLIENT, GAME])
        self.at(windows.RESTART_WINDOW_S + 4, [CLIENT], 0)
        self.finish.assert_called_once()
        self.finish.reset_mock()
        self.host._running_games[1] = (self.proc, "post", True)
        self.session = windows.WindowsSession(self.game, self.root, [CLIENT], self.proc)
        self.host._windows[1] = self.session
        self.at(300, [CLIENT, GAME])
        self.at(305, [], 0)
        self.finish.assert_called_once()

    def test_force_terminate_ends_the_wait_and_leaves_the_launcher(self):
        from nago_launcher.lifecycle import termination
        self.at(3, [CLIENT, GAME])
        self.at(12, [CLIENT], 0)
        with (patch.object(termination, "NAGOMessageBox") as prompt,
              patch.object(os, "killpg") as group):
            prompt.return_value.result_label.return_value = "Force Terminate"
            self.host.terminate(self.game)
            prompt.assert_called_once()
            group.assert_not_called()
        self.host._poll_running_games()
        self.finish.assert_called_once()


class AutoOpenCase(DesktopCase):
    def setUp(self):
        super().setUp()
        self.exe = self.root / LAUNCHER
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        self.library = LibraryPage(config.load_config())
        self.tools = LibraryPage(config.load_config(), is_tool=1)
        for page in (self.library, self.tools):
            self.addCleanup(page.deleteLater)
            self.addCleanup(page.lifecycle.shutdown)
        self.games, self.host = self.library.lifecycle, self.tools.lifecycle
        self.games.peer, self.host.peer = self.host, self.games
        self.util = dict(id=5, name="Rockstar", game_type="proton", is_tool=1, open_with_nago=1,
                         exe_path=str(self.exe), prefix_path=str(self.root), proton_path="GE-Proton")
        self.game = dict(id=1, name="RDR2", game_type="proton", exe_path="/games/RDR2/RDR2.exe",
                         prefix_path=str(self.root), proton_path="GE-Proton")
        self.replace(runners, "find_umu_run", return_value="/fixture/umu-run")
        self.warnings = []
        self.host.status_warning.connect(self.warnings.append)

    def started(self, proc=None):
        """The launcher, as if NAGO had opened it a moment ago."""
        proc = proc or Mock(pid=999, poll=Mock(return_value=None))
        self.host._auto_opened[5] = dict(name="Rockstar", prefix=windows._norm_prefix_path(self.root),
                                         game=self.util, at=time.monotonic())
        self.host._entries[5] = self.util
        self.host._running_games[5] = (proc, "", False)
        session = self.host._windows[5] = windows.WindowsSession(self.util, self.root, [], proc)
        return session


class AutoOpenTests(AutoOpenCase):
    def test_only_switched_on_launchers_open(self):
        def fake(game):
            self.host._launching_games.add(game["id"])
        opened = self.replace(self.host, "launch", side_effect=fake)
        self.replace(auto_open, "_prefix_busy", return_value=False)
        self.host.open_with_nago([
            dict(self.util, id=6, open_with_nago=0),
            dict(self.util, id=7, exe_path=str(self.root / "ModOrganizer.exe")),
            dict(self.util, id=8, exe_path=str(self.exe) + "/gone/upc.exe"),
            self.util])
        opened.assert_called_once_with(self.util)
        self.assertEqual(self.host.auto_opened_ids(), {5})
        self.host._launching_games.clear()

    def test_prefix_in_use_is_left_alone(self):
        opened = self.replace(self.host, "launch")
        self.replace(auto_open, "_prefix_busy", return_value=True)
        self.host.open_with_nago([self.util])
        opened.assert_not_called()
        self.assertIn("already running", self.warnings[0])

    def test_game_waits_until_the_launcher_is_up(self):
        session = self.started()
        self.assertIsNone(self.games._launcher_opening(dict(self.game, prefix_path=str(self.root / "x"))))
        name, ready = self.games._launcher_opening(self.game)
        self.assertEqual((name, ready()), ("Rockstar", False))
        worker = launch._LaunchPrepWorker(self.game, {})
        worker.launcher_opening = (name, ready)
        order = []
        worker.ready.connect(lambda _prep: order.append("game"))

        def up(_secs):
            order.append("wait")
            if len(order) == 3:
                session.started = 1.0
        with patch.object(launch.time, "sleep", side_effect=up):
            worker.run()
        self.assertEqual(order, ["wait"] * 3 + ["game"])
        self.assertIsNone(self.games._launcher_opening(self.game))

    def test_wait_is_limited_and_ends_if_the_launcher_dies(self):
        self.started()
        _, ready = self.games._launcher_opening(self.game)
        self.host._running_games.pop(5)
        self.assertTrue(ready())
        self.started()
        self.host._auto_opened[5]["at"] -= auto_open._OPENING_MAX_S + 1
        self.assertIsNone(self.games._launcher_opening(self.game))

    def test_opening_it_by_hand_makes_it_an_ordinary_utility(self):
        self.started()
        self.host._running_games.pop(5)         # closed by the user
        self.replace(self.host, "_preflight_launch", return_value=None)
        self.host.launch(self.util)
        self.assertEqual(self.host._auto_opened, {})

    def test_running_peer_keeps_the_proton_build_that_is_on_disk(self):
        exe = self.root / "Demo.exe"
        exe.touch()
        self.replace(launch_build, "_per_game_shader_cache_on", return_value=False)
        self.replace(launch_build, "_umu_since", return_value=None)      # check is due
        self.replace(launch_build, "_newest_local_auto_proton", return_value="/p/GE-Proton11-19")
        prep = dict(gamescope_active=False, gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True)
        for running, expected in ((True, "/p/GE-Proton11-19"), (False, "GE-Proton")):
            if running:
                self.started()
            else:
                self.host._running_games.clear()
            plan = launch_build.new_plan(self.games, dict(self.game, exe_path=str(exe)), prep)
            launch_build.fill_plan(self.games, plan)
            self.assertEqual(plan.env["PROTONPATH"], expected)

    def test_optiscaler_is_removed_while_the_launcher_stays_open(self):
        self.replace(optiscaler, "_load_state", return_value={"1": {"gen": 3}})
        self.replace(optiscaler, "_prefix_busy", return_value=4)
        self.replace(optiscaler, "_steam_active", return_value=False)
        undeploy = self.replace(optiscaler, "_undeploy")
        rows = self.replace(wine_reg, "_wine_procs_by_prefix")
        key = windows._norm_prefix_path(self.root)
        steps = [[CLIENT, GAME], [CLIENT, GAME], [CLIENT], [CLIENT]]

        def sleep(_secs):
            self.assertTrue(steps, "never cleaned up")
            rows.return_value = {key: steps.pop(0)}
        self.replace(optiscaler, "_GAME_ENDED", {})
        optiscaler.optiscaler_game_ended(1)
        with (patch.object(optiscaler.time, "sleep", side_effect=sleep),
              patch.object(optiscaler.threading, "Thread") as thread):
            optiscaler.optiscaler_cleanup_when_idle(1, str(self.root), 3)
            thread.call_args.kwargs["target"]()
        self.assertEqual(steps, [])
        undeploy.assert_called_once_with("1", generation=3)


class CloseTests(AutoOpenCase):
    def wine(self, image, name="wine"):
        """A real process that looks like a Windows program in this prefix."""
        code = ("import signal,sys,time,ctypes;"
                f"ctypes.CDLL(None).prctl(15, {name.encode()!r}, 0, 0, 0);"
                "signal.signal(signal.SIGINT, lambda *a: sys.exit(0));"
                "print('up', flush=True); time.sleep(60)")
        proc = subprocess.Popen([image, "-c", code], executable=sys.executable,
                                # PYTHONHOME: under a made-up name, 3.10 can't find its library.
                                env={**os.environ, "WINEPREFIX": str(self.root / "pfx"),
                                     "PYTHONHOME": sys.base_prefix},
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline(), "up\n")
        return proc

    def test_idle_launcher_closes_gently_and_a_used_one_stays(self):
        server = self.wine("/opt/wineserver", "wineserver")
        self.wine("C:\\Program Files\\Rockstar Games\\Launcher\\Launcher.exe")
        self.started(server)
        self.assertEqual(self.host.launchers_to_close(), {5})
        # A game started from the launcher's own window, unknown to NAGO.
        game = self.wine("Z:\\games\\RDR2\\RDR2.exe")
        self.assertEqual(self.host.launchers_to_close(), set())
        game.kill()
        game.wait()
        self.games._entries[1] = self.game      # and one NAGO started
        self.games._running_games[1] = (Mock(pid=1), "", False)
        self.assertEqual(self.host.launchers_to_close(), set())
        self.games._running_games.clear()

        kill = self.replace(auto_open, "_kill_wineserver_for_prefix")
        for thread in self.host.close_launchers(self.host.launchers_to_close()):
            thread.join(8)
        self.assertEqual(server.poll(), 0)
        kill.assert_not_called()

    def test_stubborn_launcher_is_swept(self):
        self.replace(auto_open, "_CLOSE_WAIT_S", 0.1)
        kill = self.replace(auto_open, "_kill_wineserver_for_prefix")
        self.started()
        for thread in self.host.close_launchers({5}):
            thread.join(5)
        kill.assert_called_once_with(str(self.root))


class WindowTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.replace(main_window, "sweep_orphan_comets")
        self.win = main_window.MainWindow()
        self.addCleanup(self.win.deleteLater)
        self.box = self.replace(main_window, "NAGOMessageBox")
        self.box.return_value.result_label.return_value = "Cancel"
        self.host = self.win.tools_page.lifecycle
        self.host._running_games[5] = (Mock(pid=999), "", False)
        self.host._auto_opened[5] = dict(name="Rockstar", prefix="/p", game={}, at=0)
        self.win.tools_page._all_games = [dict(id=5, name="Rockstar")]

    def test_quit_does_not_ask_about_an_idle_launcher(self):
        self.replace(self.host, "launchers_to_close", return_value=set())
        event = QCloseEvent()
        self.win.closeEvent(event)
        self.assertFalse(event.isAccepted())        # in use: asks as before
        self.box.reset_mock()
        self.host.launchers_to_close.return_value = {5}
        close = self.replace(self.host, "close_launchers", return_value=["thread"])
        event = QCloseEvent()
        self.win.closeEvent(event)
        self.assertTrue(event.isAccepted())
        self.box.assert_not_called()
        close.assert_called_once_with({5})
        self.assertEqual(self.win._comet_reapers, ["thread"])
        self.win._comet_reapers = []

    def test_open_launcher_does_not_keep_the_window_hidden_or_the_screen_awake(self):
        self.win.config.update(tray_on_game_run=True, tray_show_on_exit=True)
        self.assertEqual(self.win._keepawake_running_games(), [])
        self.win._hidden_for_game = True
        restore = self.replace(self.win, "_tray_restore")
        self.win._maybe_show_after_game()
        restore.assert_called_once()


class SwitchTests(AutoOpenCase):
    def test_switch_shows_for_launchers_and_is_saved(self):
        con = self.connect()
        con.execute("INSERT INTO games(id,name,exe_path,game_type,is_tool,prefix_path,proton_path) "
                    "VALUES (5,'Rockstar',?,'proton',1,?,'GE-Proton')", (str(self.exe), str(self.root)))
        con.commit()
        self.tools._initial_reload()

        def edit(change):
            def interact(dialog):
                dialog.show()
                dialog._v2_go("launch")
                change(dialog)
                dialog._save()
                return dialog.result()
            with patch.object(GameDialog, "exec", interact):
                self.tools._edit_game(self.tools._entry_row(5))
            return self.tools._entry_row(5)["open_with_nago"]

        def on(dialog):
            self.assertTrue(dialog._open_with_nago_cb.isVisible())
            dialog._open_with_nago_cb.setChecked(True)
        self.assertEqual(edit(on), 1)
        self.assertEqual(edit(lambda d: self.assertTrue(d._open_with_nago_cb.isChecked())), 1)

        other = self.root / "ModOrganizer.exe"
        other.touch()

        def another_exe(dialog):
            dialog._active_exe_input().setText(str(other))
            self.assertFalse(dialog._open_with_nago_cb.isVisible())
        self.assertEqual(edit(another_exe), 0)
