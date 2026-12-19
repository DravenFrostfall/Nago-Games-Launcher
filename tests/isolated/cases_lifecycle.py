"""Card requests, actual native process exit and simulated Steam handoffs."""
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QStackedWidget, QWidget
from nago_launcher.game_dialog import GameDialog
from nago_launcher import config, db, launch, launch_build, runners
from nago_launcher.lifecycle import backups, controller, monitor, termination
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


class LifecycleTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.page = LibraryPage(config.load_config())
        self.page._initial_done = True
        self.addCleanup(self.page.deleteLater)
        self.sessions = self.page.lifecycle
        self.sessions._hdr_games = {}
        self.addCleanup(self.sessions.shutdown)
        self.con = self.connect()
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES ('Demo','steam','321')")
        self.con.commit()
        self.page.reload()
        self.card = self.page._cards[1]
        self.game = self.card.game

    def handoff(self):
        plan = SimpleNamespace(game=self.game, gtype="steam")
        self.sessions._register_launch(plan, Mock())
        self.sessions._ensure_poll_running()
        self.assertTrue(self.sessions.busy(1))
        self.assertEqual(self.page.running_ids(), set())
        self.assertFalse(self.card.is_running)

    def test_native_launch_from_card_through_real_prep_worker_and_exit(self):
        exe = self.root / "demo.sh"
        exe.write_text('#!/bin/sh\nprintf "%s" "$NAGO_TEST_VALUE" > "$1"\n')
        exe.chmod(0o700)
        result = self.root / "test output"
        self.game.update(game_type="native", exe_path=str(exe), launch_args=f'"{result}"',
                         env_vars='NAGO_TEST_VALUE="local value"')
        self.page.update_config(dict(self.page.config, global_env="NAGO_TEST_VALUE=global"))
        launched, exited, changes = [], [], []
        self.page.game_launched.connect(launched.append)
        self.page.game_exited.connect(exited.append)
        self.page.running_changed.connect(lambda: changes.append(self.page.running_ids()))
        self.sessions._poll_timer.setInterval(25)
        error = self.replace(controller.NAGOMessageBox, "critical")
        self.replace(self.sessions, "_log_resolved_proton")
        self.card.launch_requested.emit(self.game)
        self.assertTrue(self.card.is_launching)
        self.card.launch_requested.emit(self.game)
        deadline = time.monotonic() + 5
        while not exited and not error.called and time.monotonic() < deadline:
            QTest.qWait(20)
        error.assert_not_called()
        self.assertEqual(len(launched), 1)
        self.assertEqual(exited, [1])
        self.assertEqual(changes, [{1}, set()])
        self.assertEqual(result.read_text(), "local value")
        self.assertFalse(self.sessions.busy(1))
        self.assertFalse(self.sessions._poll_timer.isActive())
        self.assertFalse(self.card.is_running)

    def test_steam_session_survives_rebuild_and_counts_only_game_time(self):
        self.handoff()
        self.sessions._session_starts[1] -= 600
        self.sessions.flush_all_playtime()
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 0)
        self.replace(monitor, "_steam_running_pid_map", side_effect=[{"321": {123}}, {}])
        self.replace(monitor, "_any_pid_alive", return_value=False)
        hook = self.replace(monitor, "_fire_steam_exit_post_cmd_async")
        self.sessions._poll_timer.timeout.emit()
        self.assertTrue(self.card.is_running)
        self.page.reload()
        self.assertIsNot(self.page._cards[1], self.card)
        self.assertTrue(self.page._cards[1].is_running)
        self.sessions._session_starts[1] -= 95
        self.sessions._poll_timer.timeout.emit()
        self.assertFalse(self.page._cards[1].is_running)
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 2)
        self.assertFalse(self.sessions.busy(1))
        hook.assert_called_once()

    def test_steam_timeout_releases_hdr_without_fake_exit(self):
        self.handoff()
        self.sessions._hdr_games[1] = "restore"
        self.sessions._steam_watched["321"] = (1, "post", time.monotonic() - 1810)
        self.replace(monitor, "_steam_running_pid_map", return_value={})
        restore = self.replace(self.sessions, "_run_hdr_restore")
        hook = self.replace(monitor, "_fire_steam_exit_post_cmd_async")
        self.sessions._poll_running_games()
        restore.assert_called_once()
        hook.assert_not_called()
        self.assertFalse(self.sessions.busy(1))
        self.assertFalse(self.sessions._poll_timer.isActive())
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 0)

    def test_shutdown_only_credits_remaining_minutes(self):
        self.sessions._session_starts[1] = time.monotonic() - 329
        self.sessions._ensure_poll_running()
        self.sessions.flush_all_playtime()
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 5)
        self.sessions._session_starts[1] -= 10
        self.sessions.shutdown()
        self.sessions.shutdown()
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 6)
        self.assertFalse(self.sessions._poll_timer.isActive())

    def test_late_steam_total_cannot_shrink_local_session(self):
        self.page.update_config(dict(self.page.config, steam_api_key="test"))
        worker = self.replace(monitor, "SteamPlaytimeWorker").return_value
        self.sessions._sync_steam_playtime(1, "321")
        apply = worker.done.connect.call_args.args[0]
        apply({"321": 80})
        apply({"321": 30})
        self.assertEqual(db.db_get_game(1)["playtime_minutes"], 80)

    def test_cancelled_worker_cannot_replace_retry(self):
        self.game.update(game_type="native", exe_path="/bin/true")
        box = self.replace(termination, "NAGOMessageBox").return_value
        box.result_label.return_value = "Cancel launch"
        with patch.object(launch._LaunchPrepWorker, "start"):
            self.card.launch_requested.emit(self.game)
            old = self.sessions._launch_prep_workers[1]
            self.card.force_terminate_requested.emit(self.game)
            self.assertFalse(self.card.is_launching)
            self.card.launch_requested.emit(self.game)
            retry = self.sessions._launch_prep_workers[1]
            self.assertIsNot(old, retry)
            comet = Mock()
            old.ready.emit(dict(game=self.game, comet_proc=comet))
            old.finished.emit()
            comet.terminate.assert_called_once()
            self.assertIs(self.sessions._launch_prep_workers[1], retry)
            self.assertTrue(self.card.is_launching)
            self.card.force_terminate_requested.emit(self.game)
            retry.finished.emit()
            self.assertFalse(self.sessions.busy(1))

    def test_exit_backup_uses_launched_prefix_and_current_backup_preferences(self):
        measured = []
        self.sessions.prefix_exited.connect(measured.append)
        active = self.root / "shared"
        changed = self.root / "changed"
        game = dict(self.game, game_type="proton", auto_backup=1, prefix_path="")
        plan = SimpleNamespace(game=game, gtype="proton", pfx=str(active),
                               runner=runners.Runner("umu", "/fixture/umu-run"),
                               env={"NAGO_KEEP_SERVICES": "1"}, tool_dpi_wrapped=False)
        self.replace(self.sessions, "_dx_arm")
        self.replace(self.sessions, "_log_resolved_proton")
        self.replace(self.sessions, "_report_crash_hint")
        proc = Mock(pid=123)
        proc.poll.return_value = 0
        self.sessions._register_launch(plan, proc)
        self.con.execute("UPDATE games SET game_type='proton', prefix_path=?, "
                         "ludusavi_title='Latest match', ludusavi_confirmed=1, use_ludusavi=1 WHERE id=1",
                         (str(changed),))
        self.con.commit()
        self.replace(backups._engine, "available", return_value=True)
        job = self.replace(backups, "run_job")
        self.sessions._poll_running_games()
        job.assert_called_once()
        _, snapshot, title, mode = job.call_args.args
        self.assertEqual((snapshot["prefix_path"], title, mode), (str(active), "Latest match", "auto"))
        self.assertEqual(measured, [str(active)])
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(changed))
        self.assertNotIn(1, self.sessions._entries)

    def test_umu_uses_active_tool_prefix_even_after_edit(self):
        tools = LibraryPage(self.page.config, is_tool=1)
        tools._initial_done = True
        self.addCleanup(tools.deleteLater)
        self.addCleanup(tools.lifecycle.shutdown)
        self.sessions.peer = tools.lifecycle
        self.replace(tools.lifecycle, "_dx_arm")
        prefix = self.root / "shared"
        prefix.mkdir()
        exe = self.root / "game.exe"
        exe.touch()
        game = dict(self.game, game_type="proton", exe_path=str(exe),
                    prefix_path=str(prefix), proton_path="GE-Proton")
        tool = dict(game, id=2, name="Utility", is_tool=1, prefix_path="", proton_path="")
        active = SimpleNamespace(game=tool, gtype="proton", pfx=str(prefix),
                                 runner=runners.Runner("umu", "/fixture/umu-run", "GE-Proton", "GE-Proton"),
                                 env={"NAGO_KEEP_SERVICES": "1"}, tool_dpi_wrapped=False)
        tools.lifecycle._register_launch(active, Mock(pid=123))
        tool["prefix_path"] = str(self.root / "changed")
        self.replace(runners, "find_umu_run", return_value="/fixture/umu-run")
        self.replace(launch_build, "_per_game_shader_cache_on", return_value=False)
        prep = dict(gamescope_active=False, gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True)
        plan = launch_build.new_plan(self.sessions, game, prep)
        launch_build.fill_plan(self.sessions, plan)
        self.assertFalse(plan.status)
        self.assertEqual(plan.env["PROTON_VERB"], "runinprefix")
        self.assertEqual(plan.env["WINEPREFIX"], str(prefix))

    def test_edit_restore_guard_finds_session_through_page_stack(self):
        window = QWidget()
        self.addCleanup(window.deleteLater)
        stack = QStackedWidget(window)
        stack.addWidget(self.page)
        window.tools_page = self.page
        dialog = SimpleNamespace(game=self.game, parentWidget=self.page.parentWidget)
        dialog._game_running_here = lambda: GameDialog._game_running_here(dialog)
        warning = self.replace(controller.NAGOMessageBox, "warning")
        self.assertFalse(GameDialog._restore_blocked_by_running(dialog))
        self.handoff()
        self.assertTrue(GameDialog._restore_blocked_by_running(dialog))
        warning.assert_called_once()
