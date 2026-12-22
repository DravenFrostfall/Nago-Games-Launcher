"""Simulate Wine handoffs and process identity changes without signalling any process."""
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nago_launcher import config, gog, launch, launch_build, prefix, processes, programs, runners
from nago_launcher.lifecycle import monitor, termination, timeline, windows
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


CLIENT = (30, r"c:\program files\rockstar games\launcher\launcher.exe")
GAME = (40, r"z:\games\rdr2\rdr2.exe")
OTHER = (50, r"z:\games\rdr2\editor.exe")
UBISOFT_LAUNCHER = r"C:\Program Files (x86)\Ubisoft\Ubisoft Game Launcher\upc.exe"


class SessionCase(DesktopCase):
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
        self.session.observe(now, rows, set(tree), self.graphics)
        self.host._poll_running_games()


class WindowsSessionTests(SessionCase):
    def test_rdr2_rockstar_sign_in_cannot_trigger_exit_actions(self):
        self.graphics.return_value.api = "vulkan"
        self.observe(2.6, [GAME])
        self.assertEqual(self.session.rendered, 2.6)
        self.observe(21, [CLIENT])
        self.observe(32, [CLIENT])
        self.observe(150, [CLIENT])
        self.finish.assert_not_called()
        self.assertTrue(self.host.busy(1))
        self.observe(155, [CLIENT, (41, GAME[1])])
        self.assertEqual(self.session.alive(), {41})
        self.finish.assert_not_called()
        self.observe(200, [CLIENT], 0)
        self.host._poll_running_games()
        self.finish.assert_called_once_with(1, "post", True, 0)
        self.assertFalse(self.host.busy(1))
        self.proc.kill.assert_not_called()

    def test_live_game_delays_cleanup_after_runner_exits(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(30, [CLIENT, GAME], 0)
        self.finish.assert_not_called()
        self.observe(60, [CLIENT], 0)
        self.finish.assert_called_once_with(1, "post", True, 0)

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

    def test_only_tracked_peers_select_runinprefix(self):
        exe = self.root / "Demo.exe"
        exe.touch()
        game = dict(self.game, exe_path=str(exe))
        self.replace(runners, "find_umu_run", return_value="/fixture/umu-run")
        self.replace(launch_build, "_per_game_shader_cache_on", return_value=False)
        peers = self.replace(self.host, "_prefix_peers_running")
        for expected in (False, True):
            peers.return_value = ["Utility"] if expected else []
            prep = dict(gamescope_active=False, gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True,
                        wine_before=(str(self.root), [CLIENT]))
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
        self.finish.assert_not_called()
        self.observe(102, [bootstrap], 0)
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

    def test_no_sign_in_delay_after_runner_and_game_exit(self):
        self.session.store_installed = True
        self.graphics.return_value = None
        self.observe(1, [GAME])
        self.observe(2, [], 0)
        self.finish.assert_called_once_with(1, "post", True, 0)

    def test_failed_runner_with_client_reports_actual_code(self):
        self.observe(1, [CLIENT], 1)
        self.finish.assert_called_once_with(1, "post", True, 1)

    def test_shutdown_leaves_the_launcher_gap_out_of_playtime(self):
        self.host._session_starts[1] = 1
        self.observe(2, [GAME])
        self.observe(62, [CLIENT])
        self.observe(500, [CLIENT, (41, GAME[1])])
        with (patch("nago_launcher.lifecycle.monitor.db_con") as connect,
              patch("nago_launcher.lifecycle.monitor.time.monotonic", return_value=560)):
            self.host.shutdown()
            update = connect.return_value.execute.call_args_list[0]
            self.assertEqual(update.args[1], (2, 2, 1))
        self.assertTrue(self.session.stop.is_set())

    def test_no_visible_processes_cannot_end_live_runner(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(10, [])
        self.observe(200, [])
        self.finish.assert_not_called()


class PlaytimeTests(SessionCase):
    """Playtime follows the game, never the launcher around it."""

    def played(self, now):
        return self.session.play_seconds(now)

    def test_rdr2_trace_of_19_december(self):
        self.observe(2, [GAME])
        self.observe(21, [CLIENT])
        self.observe(39, [CLIENT, (41, GAME[1])])
        self.observe(147, [CLIENT])
        self.observe(179, [], 0)
        # 108 s in the game and the first copy's 19 s, not 179 s.
        self.assertEqual(self.played(179), 127)
        self.finish.assert_called_once()

    def test_launcher_left_open_for_hours_adds_nothing(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(61, [CLIENT, SERVICE])
        self.assertEqual(self.played(7200), 60)
        self.finish.assert_not_called()

    def test_cancelled_sign_in_is_not_playtime(self):
        self.observe(1, [CLIENT])
        self.observe(600, [CLIENT])
        self.assertEqual(self.played(600), 0)

    def test_unknown_game_program_still_counts(self):
        self.observe(1, [CLIENT, (70, r"z:\elsewhere\realgame.exe")])
        self.observe(3601, [CLIENT])
        self.assertEqual(self.played(4000), 3600)

    def test_unknown_launcher_parts_do_not_count_but_games_inside_do(self):
        folder = "c:\\program files (x86)\\ubisoft\\ubisoft game launcher\\"
        client, part = (30, folder + "upc.exe"), (31, folder + "newhelper.exe")
        self.observe(1, [client, part])
        self.observe(100, [client, part, (70, folder + "games\\ac\\bin_plus\\ac_plus.exe")])
        self.observe(160, [client, part])
        # The client goes first. Its helper is still not the game.
        self.observe(200, [part])
        self.assertEqual(self.played(900), 60)

    def test_bootstrap_window_left_open_does_not_count(self):
        self.session.base = "gamelauncher.exe"
        self.session.exe = "/games/rdr2/gamelauncher.exe"
        self.session.spellings = {self.session.exe}
        boot = (60, r"z:\games\rdr2\gamelauncher.exe")
        self.observe(0, [boot, GAME], tree={40})
        self.observe(60, [boot])
        self.assertEqual(self.played(500), 60)

    def test_falls_back_to_time_since_play(self):
        self.assertIsNone(self.played(50))      # nothing visible yet
        self.session.before = self.session.existing = {GAME[0]}
        self.observe(1, [GAME])                 # only what ran before Play
        self.assertIsNone(self.played(50))
        self.session.tool = True
        self.observe(2, [OTHER])
        self.assertIsNone(self.played(50))      # a Utility
        with patch.object(monitor.time, "monotonic", return_value=100):
            self.assertEqual(self.host._session_seconds(1, 40), 60)

    def test_failed_monitoring_never_loses_the_rest(self):
        self.observe(1, [GAME])
        self.observe(61, [CLIENT])
        self.session.failed = True
        self.assertEqual(self.played(161), 160)

    def test_watcher_keeps_counting_after_the_runner_exits(self):
        clock, rows = [0.0], [GAME]
        self.proc.poll.return_value = 0
        self.replace(timeline, "_wine_procs_by_prefix",
                     side_effect=lambda pfx, **_: {next(iter(pfx)): list(rows)})
        self.replace(timeline, "_dx_scan_maps", self.graphics)
        self.replace(timeline.time, "monotonic", side_effect=lambda: clock[0])
        self.replace(windows, "birth", side_effect=lambda pid: 1 if rows else None)
        key = windows._norm_prefix_path(self.root)
        plan = SimpleNamespace(pfx=self.root, game=self.game, prep={"wine_before": (key, [])})

        class Stop:
            def __init__(self): self.on = False
            def is_set(self): return self.on
            def set(self): self.on = True
            def wait(self, seconds):
                clock[0] += seconds
                if clock[0] >= 300:
                    rows.clear()

        self.replace(windows.threading, "Event", Stop)
        self.replace(timeline.threading, "Thread", lambda target, **_: _SyncThread(target))
        self.host._observe_timeline(plan, self.proc, 0.0, 0.0)
        session = self.host._windows[1]
        self.assertFalse(session.failed)
        self.assertAlmostEqual(session.play_seconds(9999), 300, delta=2.5)


SERVICE = (80, r"c:\program files\rockstar games\launcher\rockstarservice.exe")


class _SyncThread:
    def __init__(self, target, **_):
        self.target = target

    def start(self):
        self.target()


class StuckSessionTests(SessionCase):
    """Force Terminate and leftover services must always be able to end a session."""

    def force(self, peers=(), everything="Cancel", game=None):
        warn = []
        self.host.status_warning.connect(warn.append)
        self.replace(self.host, "_prefix_peers_running", return_value=list(peers))
        self.replace(termination.threading, "Thread", _SyncThread)
        self.replace(termination, "iter_wine_prefixes", return_value=[])
        sweep = self.replace(termination, "_kill_wineserver_for_prefix")
        with (patch.object(termination, "NAGOMessageBox") as prompt,
              patch.object(os, "getpgid", return_value=999),
              patch.object(os, "killpg") as group,
              patch.object(termination, "stop_verified", return_value=1) as stop):
            self.prompts = prompt
            prompt.return_value.result_label.side_effect = ["Force Terminate", everything]
            self.host.terminate(game or self.game)
        return warn, group, sweep, stop

    def assert_whole_launch_stopped(self, warn, group, sweep, stop):
        self.assertEqual(warn, [])
        group.assert_called_once_with(999, termination.signal.SIGKILL)
        self.assertEqual(sweep.call_args.args[0], self.session.prefix)
        stop.assert_not_called()

    def test_launcher_left_open_after_game_quits(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(60, [CLIENT])
        self.assert_whole_launch_stopped(*self.force())
        self.assertTrue(self.session.forced)

    def test_crash_reporter_left_after_game(self):
        self.observe(1, [GAME])
        self.observe(60, [(71, r"z:\games\rdr2\crashreporter.exe")])
        self.assert_whole_launch_stopped(*self.force())

    def test_unrecognised_game_exe_stops_runner_group(self):
        self.observe(1, [(70, r"z:\elsewhere\realgame.exe")])
        self.assert_whole_launch_stopped(*self.force())

    def test_missing_snapshot_still_stops_launch(self):
        self.host._windows.pop(1)
        warn, group, sweep, stop = self.force()
        self.assertEqual(warn, [])
        group.assert_called_once()
        self.assertEqual(sweep.call_args.args[0], self.session.prefix)

    def test_shared_prefix_asks_before_stopping_others(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(60, [CLIENT])
        warn, group, sweep, stop = self.force(peers=["Rockstar Launcher"])
        self.assertIn("Rockstar Launcher", self.prompts.call_args.args[2])
        group.assert_not_called()
        sweep.assert_not_called()
        self.assertFalse(self.session.forced)

    def test_frozen_game_beside_launcher_utility_is_never_a_dead_end(self):
        self.observe(1, [CLIENT, GAME])
        self.observe(60, [CLIENT])
        self.assert_whole_launch_stopped(*self.force(peers=["Rockstar Launcher"],
                                                     everything="Stop Everything"))

    def test_launcher_utility_beside_frozen_game_is_never_a_dead_end(self):
        game = dict(self.game, is_tool=1, exe_path=str(self.root /
                    "drive_c/program files/rockstar games/launcher/launcher.exe"))
        self.session = windows.WindowsSession(game, self.root, [], self.proc)
        self.host._windows[1] = self.session
        self.host._entries[1] = game
        self.observe(1, [CLIENT])
        self.replace(termination, "snapshot", return_value=(self.session.prefix, [CLIENT, GAME]))
        warn, group, sweep, stop = self.force(peers=["Red Dead Redemption 2"], game=game)
        sweep.assert_not_called()
        warn, group, sweep, stop = self.force(peers=["Red Dead Redemption 2"], game=game,
                                              everything="Stop Everything")
        self.assert_whole_launch_stopped(warn, group, sweep, stop)

    def test_program_running_before_launch_is_named(self):
        self.session = windows.WindowsSession(self.game, self.root, [OTHER], self.proc)
        self.host._windows[1] = self.session
        self.observe(1, [OTHER, CLIENT])
        self.replace(termination, "snapshot", return_value=(self.session.prefix, [OTHER, CLIENT]))
        warn, group, sweep, _ = self.force()
        group.assert_not_called()
        sweep.assert_not_called()
        self.assertIn("already running", self.prompts.call_args.args[2])

    def test_verified_game_still_only_stops_targets(self):
        self.observe(1, [CLIENT, GAME])
        warn, group, sweep, stop = self.force()
        stop.assert_called_once_with(((40, 140),), self.session)
        group.assert_not_called()
        sweep.assert_not_called()

    def services_end_after(self, seconds):
        self.host._svc_watch[1] = dict(pfx=str(self.root), name="Game", armed=False,
                                       idle_since=None, termed=None, live=())
        self.replace(monitor, "_wine_procs_by_prefix",
                     return_value={self.session.prefix: [SERVICE]})
        self.replace(monitor, "_prefix_service_images", return_value=frozenset({SERVICE[1]}))
        kill = self.replace(monitor.os, "kill")
        clock = self.replace(monitor.time, "monotonic", return_value=100)
        self.host._watch_leftover_services()
        clock.return_value = 100 + seconds - 1
        self.host._watch_leftover_services()
        kill.assert_not_called()
        clock.return_value = 100 + seconds
        self.host._watch_leftover_services()
        kill.assert_called_once_with(SERVICE[0], monitor.signal.SIGTERM)

    def test_cancelled_sign_in_ends_leftover_services(self):
        self.graphics.return_value = None
        self.observe(1, [GAME])
        self.observe(5, [CLIENT])
        self.assertTrue(self.session.protect_services())
        self.observe(30, [SERVICE])
        self.assertFalse(self.session.protect_services())
        self.assertFalse(self.session.awaiting_client())
        self.services_end_after(monitor._SVC_GRACE_S)

    def test_store_prefix_without_client_waits_longer_but_not_forever(self):
        self.session.store_installed = True
        self.graphics.return_value = None
        self.observe(1, [GAME])
        self.observe(60, [SERVICE])
        self.assertFalse(self.session.protect_services())
        self.assertTrue(self.session.awaiting_client())
        self.services_end_after(monitor._SVC_HANDOFF_GRACE_S)

    def test_gta_v_handoff_from_warm_launcher(self):
        for real in ("gta5.exe", "gta5_enhanced.exe"):
            game = dict(self.game, exe_path="/games/GTAV/PlayGTAV.exe")
            self.session = windows.WindowsSession(game, self.root, [CLIENT], self.proc)
            self.host._windows[1] = self.session
            self.graphics.return_value = SimpleNamespace(name=real.encode(), api="dx11", launcher=False)
            # The warm Rockstar launcher starts the game outside the runner's tree.
            self.observe(1, [CLIENT, (9, r"z:\games\gtav\playgtav.exe")], tree=[9])
            self.observe(20, [CLIENT, (41, "z:\\games\\gtav\\" + real)])
            self.assertEqual(self.session.alive(), {41}, real)

    def test_other_program_in_game_folder_is_not_a_handoff(self):
        game = dict(self.game, exe_path="/games/GTAV/PlayGTAV.exe")
        self.session = windows.WindowsSession(game, self.root, [CLIENT], self.proc)
        self.host._windows[1] = self.session
        self.observe(20, [CLIENT, (42, r"z:\games\gtav\modmanager.exe")])
        self.assertEqual(self.session.alive(), set())

    def stale_service_session(self):
        self.session = windows.WindowsSession(self.game, self.root, [SERVICE], self.proc)
        self.host._windows[1] = self.session
        self.observe(1, [SERVICE, GAME])
        self.observe(60, [SERVICE])

    def test_stale_service_from_earlier_run_is_still_cleaned_up(self):
        self.stale_service_session()
        self.assertFalse(self.session.protect_services())
        self.services_end_after(monitor._SVC_GRACE_S)

    def test_stale_service_does_not_count_as_sharing_the_prefix(self):
        self.stale_service_session()
        self.replace(termination, "snapshot", return_value=(self.session.prefix, [SERVICE]))
        self.assert_whole_launch_stopped(*self.force())

    def test_registered_service_is_not_a_warm_program(self):
        svc = (81, r"c:\program files (x86)\gog galaxy\galaxycommunication.exe")
        self.replace(windows, "_prefix_service_images", return_value=frozenset({svc[1]}))
        self.session = windows.WindowsSession(self.game, self.root, [svc], self.proc)
        self.assertFalse(self.session.warm)
        self.session = windows.WindowsSession(self.game, self.root, [svc, OTHER], self.proc)
        self.assertTrue(self.session.warm)


class WritecopyTests(SessionCase):
    def plan_env(self, env_vars=""):
        exe = self.root / "Game.exe"
        exe.touch()
        game = dict(self.game, exe_path=str(exe), env_vars=env_vars)
        self.replace(runners, "find_umu_run", return_value="/fixture/umu-run")
        self.replace(launch_build, "_per_game_shader_cache_on", return_value=False)
        self.replace(self.host, "_prefix_peers_running", return_value=[])
        prep = dict(gamescope_active=False, gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True)
        plan = launch_build.new_plan(self.host, game, prep)
        launch_build.fill_plan(self.host, plan)
        return plan.env

    def test_store_launchers_turn_on_writecopy(self):
        self.assertEqual(prefix.writecopy_stores(str(self.root)), [])
        self.assertNotIn("PROTON_USE_WRITECOPY", self.plan_env())
        (self.root / "drive_c/program files (x86)/ubisoft/Ubisoft Game Launcher").mkdir(parents=True)
        (self.root / "drive_c/Program Files (x86)/Battle.net").mkdir(parents=True)
        self.assertEqual(prefix.writecopy_stores(str(self.root)), ["Ubisoft", "Battle.net"])
        self.assertEqual(self.plan_env().get("PROTON_USE_WRITECOPY"), "1")
        # Your own value always wins.
        self.assertEqual(self.plan_env("PROTON_USE_WRITECOPY=0").get("PROTON_USE_WRITECOPY"), "0")

    def test_launcher_exe_itself_counts(self):
        self.assertEqual(prefix.writecopy_stores(str(self.root), r"C:\EA\EADesktop.exe"), ["EA"])
        self.assertEqual(prefix.writecopy_stores(str(self.root), UBISOFT_LAUNCHER), ["Ubisoft"])
        self.assertEqual(prefix.writecopy_stores(str(self.root), CLIENT[1]), [])
