"""Inject failures at the Qt, process and persistence boundaries."""
import io
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt6.QtCore import QThread
from nago_launcher import backup_engine, backup_ui, config as profile, game_dialog, launch, library_page, run_in_prefix
from nago_launcher import settings_page, threads, wine_reg
from nago_launcher.lifecycle import backups, controller, termination
from nago_launcher.logs import _NAGOLog
from profile_case import DesktopCase


class ErrorTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.page = library_page.LibraryPage(profile.load_config())
        self.sessions = self.page.lifecycle
        self.sessions._hdr_games = {}
        self.con = self.connect()
        self.con.execute("INSERT INTO games(name,exe_path,game_type,ludusavi_title,ludusavi_confirmed) "
                         "VALUES ('Demo','demo','native','Demo',1)")
        self.con.commit()
        self.game = self.page._entry_row(1)
        self.warning = self.replace(library_page.NAGOMessageBox, "warning")
        self.critical = self.replace(library_page.NAGOMessageBox, "critical")

    def test_prep_start_failure_allows_retry_and_releases_hdr(self):
        self.replace(self.sessions, "_preflight_launch", return_value=[])
        self.game["hdr_enabled"] = 1
        with patch.object(QThread, "start", side_effect=RuntimeError("thread unavailable")):
            self.sessions.launch(self.game)
        self.assertFalse(self.sessions._launching_games)
        self.assertFalse(self.sessions._launch_clicked)
        self.assertFalse(self.sessions._hdr_games)
        self.assertFalse(self.sessions._launch_prep_workers)
        self.critical.assert_called_once()
        with patch.object(launch._LaunchPrepWorker, "start") as start:
            self.sessions.launch(self.game)
            start.assert_called_once()
            self.sessions._on_prep_finished(1, self.sessions._launch_prep_workers[1])
        self.assertFalse(self.sessions._hdr_games)

    def test_failed_background_start_releases_both_registries(self):
        failed = Mock()
        with patch.object(QThread, "start", side_effect=RuntimeError("no threads")):
            job = backup_ui.run_job(lambda: None, on_failed=failed)
        failed.assert_called_once()
        self.assertNotIn(job, backup_ui._JOBS)
        self.assertNotIn(job, threads._NAGOThread._running)

    def test_failed_probe_does_not_skip_user_hook_and_errors_omit_command(self):
        for error in (subprocess.TimeoutExpired("private-hook", 30),
                      subprocess.CalledProcessError(2, "private-hook")):
            worker = launch._LaunchPrepWorker(dict(self.game, hdr_enabled=1, pre_launch_cmd="private-hook"))
            result = []
            worker.ready.connect(result.append)
            with patch.object(launch, "_hdr_tool_choice", side_effect=OSError()), \
                 patch.object(subprocess, "run", side_effect=error) as hook:
                worker.run()
            hook.assert_called_once()
            self.assertTrue(hook.call_args.kwargs["check"])
            self.assertEqual(len(result[0]["warnings"]), 2)
            self.assertNotIn("private-hook", _NAGOLog.launch_text())

    def test_missing_runner_releases_launch_state_and_reports_actual_path(self):
        self.replace(self.sessions, "_preflight_launch", return_value=[])
        self.replace(self.sessions, "_game_log_path", return_value=self.root / "demo.log")
        self.replace(self.sessions, "_spawn_game", side_effect=FileNotFoundError(2, "Missing", "/bin/runner"))
        self.replace(controller, "fill_plan")
        with patch.object(launch._LaunchPrepWorker, "start", launch._LaunchPrepWorker.run):
            self.sessions.launch(self.game)
        self.assertIn("/bin/runner", self.critical.call_args.args[-1])
        self.assertFalse(self.sessions._launching_games)
        self.assertFalse(self.sessions._running_games)
        self.assertFalse(self.sessions._launch_prep_workers)

    def test_unknown_poll_result_cannot_trigger_exit_actions(self):
        proc = Mock()
        proc.poll.side_effect = [OSError(), OSError(), None, 0]
        self.sessions._running_games[1] = (proc, "post", True)
        finish = self.replace(self.sessions, "_finish_game")
        warnings = []
        self.page.status_warning.connect(warnings.append)
        for _ in range(3):
            self.sessions._poll_running_games()
            finish.assert_not_called()
            self.assertIn(1, self.sessions._running_games)
        self.assertEqual(len(warnings), 1)
        self.sessions._poll_running_games()
        finish.assert_called_once_with(1, "post", True, 0)

    def test_failed_termination_keeps_dpi_and_process_tracking(self):
        dialog = self.replace(termination, "NAGOMessageBox")
        dialog.return_value.result_label.return_value = "Force Terminate"
        proc = Mock(pid=999)
        proc.poll.return_value = None
        proc.kill.side_effect = PermissionError()
        self.replace(termination.os, "getpgid", side_effect=PermissionError())
        self.sessions._running_games[1] = (proc, "", False)
        self.sessions._tool_dpi_restore[1] = ("pending",)
        warnings = []
        self.page.status_warning.connect(warnings.append)
        self.sessions.terminate(self.game)
        self.assertTrue(warnings)
        self.assertIn(1, self.sessions._tool_dpi_restore)
        self.assertIn(1, self.sessions._running_games)

    def test_partial_backup_does_not_publish_success(self):
        card = self.page._cards[1] = Mock()
        self.replace(backups._engine, "available", return_value=True)
        self.replace(backups, "run_job", side_effect=lambda *a, **k:
                     k["on_done"](dict(anyFailed=True, fileCount=2)))
        after = Mock()
        self.sessions._auto_backup_game(1, after)
        after.assert_called_once()
        card.show_backup_pill.assert_called_with("failed")
        self.assertFalse(self.page._entry_row(1)["last_auto_backup"])
        dialog = Mock(game=self.game)
        game_dialog.GameDialog._bk_backup_done(dialog, dict(anyFailed=True, fileCount=2))
        dialog._bk_db_write.assert_not_called()
        self.assertFalse(dialog._bk_flash.call_args.kwargs["ok"])

    def test_raw_paths_failure_leaves_old_values_and_retry_works(self):
        dialog = Mock(game=self.game)
        self.con.execute("CREATE TRIGGER stop BEFORE UPDATE ON games BEGIN SELECT RAISE(ABORT,'full'); END")
        write = game_dialog.GameDialog._save_custom_paths
        self.assertFalse(write(dialog, ["/new"]))
        self.assertFalse(dialog.game["custom_save_paths"])
        self.assertFalse(self.page._entry_row(1)["custom_save_paths"])
        self.con.execute("DROP TRIGGER stop")
        self.assertTrue(write(dialog, ["/new"]))
        self.assertEqual(dialog.game["custom_save_paths"], self.page._entry_row(1)["custom_save_paths"])

    def test_settings_failure_preserves_disk_and_cache_then_retries(self):
        profile.merge_save_config({"per_game_shader_cache": False})
        old = profile.CFG_PATH.read_bytes()
        page = settings_page.SettingsPage(profile.load_config())
        page._pg_shader_cache_chk.setChecked(True)
        saved = []
        page.config_saved.connect(saved.append)
        with patch.object(profile.os, "replace", side_effect=OSError("disk full")):
            page._save()
        self.assertFalse(page._last_save_ok)
        self.assertFalse(saved)
        self.assertEqual(profile.CFG_PATH.read_bytes(), old)
        self.assertFalse(profile.load_config()["per_game_shader_cache"])
        page._save()
        self.assertTrue(saved[0]["per_game_shader_cache"])

    def test_cancelled_prefix_job_never_spawns(self):
        job = run_in_prefix._RunInPrefixWorker("wine", "demo.exe", {}, "")
        job._cancelled = True
        cancelled = Mock()
        job.cancelled.connect(cancelled)
        with patch.object(subprocess, "Popen") as spawn:
            job.run()
        spawn.assert_not_called()
        cancelled.assert_called_once()

    def test_prefix_stream_error_still_waits_for_child(self):
        job = run_in_prefix._RunInPrefixWorker("wine", "demo.exe", {}, "")
        proc = Mock(stdout=io.StringIO("output"), returncode=0)
        self.replace(job, "_log", side_effect=RuntimeError("closed"))
        with patch.object(subprocess, "Popen", return_value=proc):
            job.run()
        proc.wait.assert_called_once()
        self.assertTrue(proc.stdout.closed)
        self.assertEqual(job.returncode, 0)

    def test_failed_registry_fallback_keeps_recovery_record(self):
        self.replace(wine_reg, "_prefix_busy", return_value=False)
        self.replace(wine_reg, "_user_reg_edit", return_value=False)
        self.replace(wine_reg, "_DPI_ORIGINALS", {})
        drop = self.replace(wine_reg, "_pending_drop")
        with patch.object(subprocess, "run", return_value=Mock(returncode=1)) as reg:
            wine_reg._restore_tool_dpi("wine", {}, pfx=str(self.root))
            drop.assert_not_called()
            reg.return_value.returncode = 0
            wine_reg._restore_tool_dpi("wine", {}, pfx=str(self.root))
        drop.assert_called_once()

    def test_log_redaction_preserves_actual_runner_arguments(self):
        plan = SimpleNamespace(game=self.game, cmd=["runner", "--password", "example-secret"],
                               env={"API_KEY": "example-secret", "DXVK_HDR": "1"}, cwd=str(self.root))
        log = self.root / "game.log"
        with patch.object(subprocess, "Popen") as spawn:
            self.sessions._spawn_game(plan, log)
        self.assertNotIn("example-secret", log.read_text())
        self.assertIn("DXVK_HDR=1", log.read_text())
        self.assertEqual(spawn.call_args.args[0][-1], "example-secret")
        self.assertEqual(spawn.call_args.kwargs["env"]["API_KEY"], "example-secret")

    def test_backup_setup_error_cleans_session(self):
        sessions = self.root / "sessions"
        self.replace(backup_engine, "_SESSIONS", sessions)
        self.replace(backup_engine, "_ensure_manifest")
        self.replace(backup_engine, "remove_planted_manifest")
        session = backup_engine._Session(self.game)
        with patch.object(session, "rewrite", side_effect=OSError("disk full")):
            with self.assertRaises(OSError), session:
                self.fail("unexpectedly opened session")
        self.assertEqual(list(sessions.iterdir()), [])

    def test_edit_late_failure_rolls_back_then_retries(self):
        dialog = self.replace(library_page, "GameDialog").return_value
        dialog.exec.return_value = library_page.QDialog.DialogCode.Accepted
        dialog.result_data = dict(self.game, name="Changed", playtime_minutes=17)
        self.con.execute("""CREATE TRIGGER reject_playtime BEFORE UPDATE OF playtime_minutes
                            ON games BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        self.con.commit()
        self.page._edit_game(self.game)
        self.warning.assert_called_once()
        self.assertEqual(self.page._entry_row(1)["name"], "Demo")
        self.con.execute("DROP TRIGGER reject_playtime")
        self.con.commit()
        self.page._edit_game(self.game)
        self.assertEqual(self.page._entry_row(1)["name"], "Changed")
        self.assertEqual(self.page._entry_row(1)["playtime_minutes"], 17)

    def test_exit_with_known_crash_line_warns_in_status_bar(self):
        from nago_launcher.common import NAGO_HOME
        self.con.execute("UPDATE games SET game_type='proton'")
        self.con.commit()
        log = NAGO_HOME / "logs" / "Demo_1.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("wine: Call from 0000 to unimplemented function "
                       "winedmo.dll.winedmo_create_video_decoder, aborting\n")
        seen = []
        self.sessions.status_warning.connect(seen.append)
        self.sessions._report_crash_hint(1)
        self.assertEqual(seen, ["Demo: Video playback crash. Try Edit → Proton → Force GStreamer."])
        self.con.execute("UPDATE games SET video_decode_mode='winegstreamer'")
        self.con.commit()
        self.sessions._report_crash_hint(1)
        self.assertEqual(len(seen), 1)

    def test_corrupt_dpi_notes_survive_new_run(self):
        # The unreadable record is kept beside it for a look by hand, and the
        # new run is recorded again (it used to block every later record).
        path = self.root / "pending.json"
        path.write_text("{")
        self.replace(wine_reg, "_PENDING_PATH", path)
        wine_reg._pending_add(str(self.root), 120, "", {})
        bad = list(self.root.glob("pending.json.bad-*"))
        self.assertEqual([b.read_text() for b in bad], ["{"])
        self.assertIn(wine_reg._norm_prefix_path(str(self.root)), wine_reg._pending_load())
        wine_reg._pending_drop(str(self.root))
        self.assertEqual(wine_reg._pending_load(), {})
