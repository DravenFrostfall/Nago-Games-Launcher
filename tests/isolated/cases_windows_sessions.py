"""Simulate Wine handoffs and process identity changes without signalling any process."""
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nago_launcher import config, gog, launch, launch_build, processes, programs, runners
from nago_launcher.lifecycle import termination, windows
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


CLIENT = (30, r"c:\program files\rockstar games\launcher\launcher.exe")
GAME = (40, r"z:\games\rdr2\rdr2.exe")
OTHER = (50, r"z:\games\rdr2\editor.exe")


class WindowsSessionTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.page = LibraryPage(config.load_config())
        self.page._initial_done = True
        self.addCleanup(self.page.deleteLater)
        self.host = self.page.lifecycle
        self.addCleanup(self.host.shutdown)
        self.proc = Mock(pid=999)
        self.proc.poll.return_value = None
        self.game = dict(id=1, name="Game", game_type="proton", exe_path="/games/RDR2/RDR2.exe",
                         prefix_path=str(self.root), proton_path="GE-Proton")
        self.session = windows.WindowsSession(self.game, self.root, [], self.proc)
        self.host._windows[1] = self.session
        self.host._entries[1] = self.game
        self.host._running_games[1] = (self.proc, "post", True)
        self.replace(windows, "birth", side_effect=lambda pid: pid + 100)
        self.finish = self.replace(self.host, "_finish_game")
        self.graphics = Mock(return_value=SimpleNamespace(name=b"rdr2.exe", api="dx12", launcher=False))

    def observe(self, now, rows, code=None, tree=()):
        self.proc.poll.return_value = code
        self.session.observe(now, rows, set(tree), code, self.graphics)
        self.host._poll_running_games()

    def test_authentication_and_runner_handoff_before_exit_actions(self):
        self.graphics.return_value = None
        self.observe(1, [GAME])
        self.observe(2, [CLIENT], 0)
        self.observe(45, [CLIENT], 0)
        self.finish.assert_not_called()
        self.graphics.return_value = SimpleNamespace(name=b"rdr2.exe", api="dx12", launcher=False)
        self.observe(50, [CLIENT, (41, GAME[1])], 0)
        self.assertEqual(self.session.alive(), {41})
        self.assertEqual(self.session.rendered, 50)
        self.observe(100, [CLIENT], 0)
        self.observe(105, [CLIENT, (42, GAME[1])], 0)
        self.finish.assert_not_called()
        self.observe(110, [CLIENT], 0)
        self.observe(121, [CLIENT], 0)
        self.host._poll_running_games()
        self.finish.assert_called_once_with(1, "post", True, 0)
        self.assertFalse(self.host.busy(1))

    def test_launcher_stays_open_without_extending_game_session(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(90, [CLIENT])
        self.observe(101, [CLIENT])
        self.finish.assert_called_once_with(1, "post", True, None)
        self.proc.kill.assert_not_called()

    def test_warm_launcher_and_unrelated_apps_do_not_supply_renderer(self):
        self.session = windows.WindowsSession(self.game, self.root, [CLIENT, GAME], self.proc)
        self.host._windows[1] = self.session
        self.observe(1, [CLIENT, GAME, OTHER, (60, r"z:\different\rdr2.exe")])
        self.graphics.assert_not_called()
        self.observe(2, [CLIENT, GAME, OTHER, (41, GAME[1])])
        self.graphics.assert_called_once_with({41}, b"rdr2.exe")
        self.assertEqual(self.session.alive(), {41})
        self.assertTrue(self.session.protect_services())

    def test_real_child_with_different_name_and_matching_folder(self):
        self.graphics.return_value.name = b"actual.exe"
        self.observe(2, [CLIENT, (53, r"z:\games\rdr2\bin\actual.exe")], tree=[53])
        self.assertEqual(self.session.alive(), {53})

    def test_shared_prefix_force_only_targets_verified_game(self):
        self.observe(1, [CLIENT, GAME, OTHER])
        with (patch.object(termination, "NAGOMessageBox") as prompt,
              patch.object(termination, "stop_verified", return_value=1) as stop,
              patch.object(os, "killpg") as group):
            prompt.return_value.result_label.return_value = "Force Terminate"
            self.host.terminate(dict(self.game, game_type="native", prefix_path="/changed"))
            stop.assert_called_once_with(((40, 140),), self.session)
            group.assert_not_called()
            self.proc.kill.assert_not_called()

    def test_process_change_during_confirmation_cancels_force(self):
        self.observe(1, [CLIENT, GAME])
        with (patch.object(termination, "NAGOMessageBox") as prompt,
              patch.object(termination, "stop_verified") as stop):
            prompt.return_value.result_label.return_value = "Force Terminate"
            prompt.return_value.exec.side_effect = lambda: self.observe(2, [CLIENT, (45, GAME[1])])
            self.host.terminate(self.game)
            stop.assert_not_called()
            self.proc.kill.assert_not_called()

    def test_pid_reuse_blocks_signal(self):
        with (patch.object(os, "pidfd_open", return_value=123),
              patch.object(os, "close") as close,
              patch.object(windows.signal, "pidfd_send_signal") as send):
            self.assertEqual(windows.stop_verified(((40, 139),), self.session), 0)
            send.assert_not_called()
            close.assert_called_once_with(123)

    def test_existing_client_reuses_prefix_only_when_paths_match(self):
        exe = self.root / "Demo.exe"
        exe.touch()
        game = dict(self.game, exe_path=str(exe))
        self.replace(runners, "find_umu_run", return_value="/fixture/umu-run")
        self.replace(launch_build, "_per_game_shader_cache_on", return_value=False)
        for folder, expected in ((str(self.root), True), ("/different", False)):
            prep = dict(gamescope_active=False, gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True,
                        wine_before=(folder, [CLIENT]))
            plan = launch_build.new_plan(self.host, game, prep)
            launch_build.fill_plan(self.host, plan)
            self.assertEqual(plan.env.get("PROTON_VERB") == "runinprefix", expected)

    def test_comet_already_running_skips_both_login_paths(self):
        self.replace(gog, "COMET_BIN", self.root)
        self.replace(launch, "COMET_BIN", self.root)
        self.replace(gog, "comet_port_in_use", return_value=True)
        self.replace(launch, "comet_port_in_use", return_value=True)
        login = self.replace(gog, "gog_tokens")
        probe = self.replace(launch, "gog_tokens")
        self.replace(launch, "_hdr_tool_choice", return_value=(False, False))
        worker = launch._LaunchPrepWorker(dict(self.game, game_type="gog", use_comet=1, hdr_enabled=1),
                                         config={"comet_username": "test"})
        results = []
        worker.ready.connect(results.append)
        worker.run()
        self.assertTrue(results[0]["comet_ran"])
        self.assertFalse(results[0]["comet_warn"])
        self.assertEqual(results[0]["wine_before"][0], str(self.root))
        login.assert_not_called()
        probe.assert_not_called()

    def test_store_roles_and_wine_loader(self):
        for name in ("Battle.net.exe", "Origin.exe", "UbisoftConnect.exe", "GalaxyClient.exe"):
            self.assertTrue(programs.launcher_kind(name))
            self.assertEqual(processes._dx_program(name.encode()), b"")
        self.assertFalse(programs.is_helper(r"C:\Game\Launcher.exe"))
        self.assertTrue(programs.is_helper(CLIENT[1]))
        self.assertEqual(programs.windows_image(b"/usr/bin/wine64\0" + GAME[1].encode()), GAME[1])

    def test_generic_bootstrap_window_survives_renderer(self):
        game = dict(self.game, exe_path="/games/RDR2/Launcher.exe")
        self.session = windows.WindowsSession(game, self.root, [], self.proc)
        self.host._windows[1] = self.session
        bootstrap = (9, r"z:\games\rdr2\launcher.exe")
        self.observe(1, [bootstrap, GAME], tree=[9, 40])
        self.assertEqual(self.session.alive(), {40})
        self.observe(90, [bootstrap])
        self.observe(101, [bootstrap])
        self.finish.assert_called_once()

    def test_watch_failure_falls_back_to_runner_without_losing_live_game(self):
        self.observe(1, [CLIENT, GAME])
        self.session.failed = True
        self.proc.poll.return_value = 0
        self.host._poll_running_games()
        self.finish.assert_not_called()
        with patch.object(windows, "birth", return_value=None):
            self.host._poll_running_games()
        self.finish.assert_called_once()

    def test_late_external_app_protects_launcher_utility(self):
        game = dict(self.game, is_tool=1, exe_path=str(self.root /
                    "drive_c/program files/rockstar games/launcher/launcher.exe"))
        self.session = windows.WindowsSession(game, self.root, [], self.proc)
        self.host._windows[1] = self.session
        self.host._entries[1] = game
        self.observe(1, [CLIENT])
        with (patch.object(termination, "NAGOMessageBox") as prompt,
              patch.object(termination, "snapshot", return_value=(str(self.root), [CLIENT, GAME])),
              patch.object(termination, "stop_verified") as stop):
            prompt.return_value.result_label.return_value = "Force Terminate"
            self.host.terminate(game)
            stop.assert_not_called()
            self.proc.kill.assert_not_called()

    def test_pidfd_checks_prefix_and_image_before_signalling(self):
        self.observe(1, [CLIENT, GAME])
        with (patch.object(os, "pidfd_open", return_value=123),
              patch.object(os, "close"),
              patch.object(windows.signal, "pidfd_send_signal") as send,
              patch.object(windows.Path, "read_bytes") as read):
            env = b"WINEPREFIX=" + os.fsencode(self.root)
            read.side_effect = [env, OTHER[1].encode(), b"WINEPREFIX=/other", GAME[1].encode(),
                                env, GAME[1].encode()]
            for count in (0, 0, 1):
                self.assertEqual(windows.stop_verified(self.session.targets, self.session), count)
            send.assert_called_once_with(123, windows.signal.SIGKILL)

    def test_upscaler_excludes_launcher_and_shared_utility(self):
        self.observe(1, [CLIENT, OTHER, GAME])
        worker = launch._UpscalerLaunchWorker("upscale", "fast", self.game, self.host._running_games,
                                              prefix=str(self.root))
        worker.session = self.session
        with patch.object(launch, "_proc_descendants", return_value={30, 40, 50}):
            self.assertEqual(worker._game_pids(), ({40}, {40}))

    def test_slow_client_appears_after_stub_and_runner_exit(self):
        self.session.store_installed = True
        self.graphics.return_value = None
        self.observe(1, [GAME])
        self.observe(2, [], 0)
        self.observe(20, [], 0)
        self.finish.assert_not_called()
        self.observe(25, [CLIENT], 0)
        self.observe(47, [CLIENT, (45, GAME[1])], 0)
        self.assertEqual(self.session.alive(), {45})
        self.finish.assert_not_called()

    def test_unfinished_login_times_out_after_runner_exit(self):
        self.observe(1, [CLIENT], 0)
        self.observe(1 + windows.HANDOFF_SECONDS, [CLIENT], 0)
        self.finish.assert_called_once_with(1, "post", True, 0)

    def test_shutdown_excludes_sign_in_and_exit_grace_from_playtime(self):
        self.host._session_starts[1] = 1
        self.session.started = 2
        self.session.rendered = 100
        self.session.missing = 165
        with patch("nago_launcher.lifecycle.monitor.db_con") as connect:
            self.host.shutdown()
            update = connect.return_value.execute.call_args_list[0]
            self.assertEqual(update.args[1], (1, 1, 1))
        self.assertTrue(self.session.stop.is_set())

    def test_only_services_remain_after_game_and_client_exit(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(10, [])
        self.observe(21, [])
        self.finish.assert_called_once_with(1, "post", True, None)
