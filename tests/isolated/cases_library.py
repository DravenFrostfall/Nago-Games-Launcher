"""Regression coverage for library views, session cleanup and shared settings."""
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nago_launcher import config as profile, db, library_page
from nago_launcher.launch_build import _upscaler_env
from nago_launcher.settings_page import SettingsPage
from profile_case import DesktopCase


class LibraryTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.page = library_page.LibraryPage(profile.load_config())
        self.page._initial_done = True

    def test_filtered_reordering_preserves_hidden_and_unmatched_slots(self):
        con = self.connect()
        con.executemany("INSERT INTO games(name,exe_path,hidden,sort_pos) VALUES (?,?,?,?)",
                        [(name, str(i), i == 2, i) for i, name in
                         enumerate(["Cat A", "Dog", "Cat B", "Cat C"])])
        con.commit()
        cat = db.db_add_category("Animals")
        con.executemany("INSERT INTO game_categories(game_id,category_id,sort_pos) VALUES (?,?,?)",
                        [(i, cat, 4-i) for i in range(1, 5)])
        con.commit()
        self.page.reload("Cat")
        self.page.container.reorder_requested.emit(1, -1)
        self.page.reload("Cat", cat)
        self.assertEqual([g["id"] for g in self.page._games], [4, 1])
        self.page.container.reorder_requested.emit(1, 4)
        self.assertEqual(con.execute("SELECT id,sort_pos FROM games ORDER BY sort_pos").fetchall(),
                         [(4, 0), (2, 1), (3, 2), (1, 3)])
        self.assertEqual(con.execute("SELECT game_id,sort_pos FROM game_categories "
                                     "ORDER BY sort_pos").fetchall(),
                         [(1, 0), (3, 1), (2, 2), (4, 3)])
        self.page._apply_filter("missing", cat)
        self.assertEqual(self.page.last_count, 3)
        self.assertEqual(self.page._empty_lbl_e.text(), "No matches found")

    def test_upscaler_keeps_original_hud_and_game_keeps_hidden_limiter(self):
        controller = self.page.lifecycle
        controller._running_games[1] = (Mock(), "")
        self.addCleanup(controller._running_games.clear)
        self.addCleanup(controller._upscale_procs.clear)
        for settings, expected in (
            ({"MANGOHUD": "1", "MANGOHUD_CONFIG": "read_cfg,fps_limit=30"},
             "read_cfg,fps_limit=30,no_display=1"),
            ({"MANGOHUD": "1", "MANGOHUD_CONFIG": "fps_limit=30,no_display"},
             "fps_limit=30,no_display"),
            ({"MANGOHUD": "1", "MANGOHUD_CONFIG": "no_display=0,fps_limit=30"},
             "no_display=1,fps_limit=30"),
            ({"MANGOHUD": "1"}, "read_cfg,no_display=1"),
            ({"MANGOHUD": "0"}, None),
            ({}, None),
        ):
            env = {**settings, "MANGOHUD_CONFIGFILE": "/custom/hud.conf", "DISPLAY": ":1"}
            plan = SimpleNamespace(game={"id": 1, "name": "Test", "upscale_enabled": 1},
                                   gtype="proton", upscale_bin="", pfx="", env=env.copy())
            with self.subTest(settings=settings), patch("nago_launcher.launch._UpscalerLaunchWorker") as worker, \
                    patch("nago_launcher.lifecycle.controller.subprocess.Popen") as spawn, \
                    patch("nago_launcher.lifecycle.controller.threading.Thread"):
                with patch("shutil.which", return_value="upscale"):
                    _upscaler_env(plan)
                env.update(PROTON_ENABLE_WAYLAND="0", PROTON_USE_WAYLAND="0")
                controller._start_upscaler(plan)
                ready = worker.return_value.ready.connect.call_args.args[0]
                ready("upscale", "Test", "fast", 1, "")
                child = spawn.call_args.kwargs["env"]
                expected_env = env.copy()
                if expected is not None:
                    expected_env["MANGOHUD_CONFIG"] = expected
                self.assertEqual(child, env)
                self.assertEqual(plan.env, expected_env)

    def test_last_hdr_game_restores_display_once(self):
        self.page.lifecycle._hdr_games = {1: "restore", 2: ""}
        self.assertEqual(self.page.lifecycle._release_hdr(1), "")
        self.assertEqual(self.page.lifecycle._release_hdr(2), "restore")
        self.assertEqual(self.page.lifecycle._release_hdr(2), "")

    def test_failed_playtime_write_still_cleans_up_and_backs_up_before_post_exit(self):
        page = self.page.lifecycle
        page._hdr_games = {1: "restore"}
        upscaler = Mock()
        page._upscale_procs[1] = upscaler
        self.replace(page, "_flush_playtime", side_effect=OSError("locked"))
        log = self.replace(library_page._NAGOLog, "session")
        self.replace(page, "_set_last_played")
        self.replace(page, "_stop_comet")
        restore = self.replace(page, "_run_hdr_restore")
        backup = self.replace(page, "_auto_backup_game")
        post = self.replace(page, "_run_post_exit")
        page._finish_game(1, "sync", True, 1)
        upscaler.terminate.assert_called_once()
        self.assertIn("playtime failed", log.call_args.args[0])
        self.assertEqual(restore.call_args.args[0], "restore")
        post.assert_not_called()
        backup.call_args.kwargs["on_finished"]()
        post.assert_called_once_with("sync")


class SettingsTests(DesktopCase):
    def test_save_merges_background_changes_and_revert_drops_unsaved_edits(self):
        settings = SettingsPage(profile.load_config())
        settings._add_env_row("WINEDLLOVERRIDES", "dinput8=n,b")
        settings._pg_shader_cache_chk.setChecked(True)
        profile.merge_save_config({"umu_checked": {"runtime": 123}})
        settings._save()
        saved = json.loads(profile.CFG_PATH.read_text())
        self.assertEqual(saved["umu_checked"], {"runtime": 123})
        self.assertTrue(saved["per_game_shader_cache"])
        self.assertEqual(saved["global_env"], "WINEDLLOVERRIDES=dinput8=n,b")
        settings._pg_shader_cache_chk.setChecked(False)
        settings._add_env_row("DEBUG", "1")
        settings.revert()
        self.assertTrue(settings._pg_shader_cache_chk.isChecked())
        self.assertEqual(settings._collect_global_env(), saved["global_env"])


class GridPrototypeTests(DesktopCase):
    def test_recycling_resets_hover_and_targets_current_game(self):
        from benchmarks.virtual_grid import PooledPage

        con = self.connect()
        con.executemany("INSERT INTO games(name,exe_path,sort_pos,rating) VALUES (?,?,?,?)",
                        [(f"Game {i}", str(i), i, i % 6) for i in range(101)])
        con.commit()
        page = PooledPage(profile.load_config())
        self.addCleanup(page.close)
        page._initial_done = True
        page.resize(850, 600)
        page.show()
        page.reload()
        self.app.processEvents()
        original = dict(page._cards)
        for card in original.values():
            card._apply_hover()
            card.set_running(True)
        # Suppress fresh pointer enters during recycling, as during a wheel glide.
        page.container._set_gliding(True)
        bar = page.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.app.processEvents()
        self.assertIn(101, page._cards)
        self.assertTrue(original.keys().isdisjoint(page._cards))
        reused = set(original.values()).intersection(page._cards.values())
        self.assertTrue(reused)
        for card in reused:
            self.assertFalse(card.is_running or card._hovered or card._hover_timer.isActive())
            self.assertFalse(card._star_row.isVisible())
            self.assertEqual(card._star_row.value(), card.game["rating"])
            self.assertEqual(card._name_label.text(), card.game["name"])
        card = next(iter(reused))
        card.launch_requested.disconnect()
        received = []
        card.launch_requested.connect(received.append)
        card._hover_overlay.play_clicked.emit()
        self.assertIs(received[0], card.game)
        bar.setValue(0)
        self.assertEqual(page._cards[1].game["name"], "Game 0")
        page._apply_filter("no match")
        self.assertTrue(page._empty_lbl_e.isVisible())
        page._apply_filter()
        self.assertIn(1, page._cards)
