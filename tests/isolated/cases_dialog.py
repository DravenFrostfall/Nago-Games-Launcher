"""Drive real Qt controls, save through LibraryPage and build a launch plan."""
import json
import shutil
from unittest.mock import Mock, patch

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import QDialog

from nago_launcher import config as profile, db, game_dialog, launch, launch_build, main_window, settings_page
from nago_launcher.game_dialog import GameDialog
from nago_launcher.game_settings import FpsLimiter
from nago_launcher.game_editor import graphics, saving, sources
from nago_launcher.gog import SYSTEM_WINE_SENTINEL
from nago_launcher.library_page import LibraryPage
from profile_case import DesktopCase


class DialogCase(DesktopCase):
    """Library page + one Proton game, and helpers to edit and launch it.
    No tests of its own, so other files can build on it."""
    def setUp(self):
        super().setUp()
        self.binaries = {"gamescope", "upscale", "mangohud", "umu-run", "steam"}
        self.replace(shutil, "which", lambda name: "/fixture/" + name if name in self.binaries else None)
        self.replace(graphics._HDRScanWorker, "start", lambda worker: worker.finished.emit())
        self.replace(game_dialog.NAGOMessageBox, "warning", side_effect=AssertionError)
        self.replace(sources, "find_steam_games", return_value=[dict(name="Demo", appid="123")])
        self.config = profile.load_config()
        self.page = LibraryPage(self.config)
        self.exe = self.root / "Demo Game.exe"
        self.exe.touch()
        self.con = self.connect()
        self.con.execute("INSERT INTO games(name,game_type,exe_path,playtime_minutes) "
                         "VALUES ('Demo','proton',?,42)", (str(self.exe),))
        self.con.commit()
        self.game_id = 1

    def row(self):
        return self.page._entry_row(self.game_id)

    def edit(self, change):
        # Replace only the modal event loop. Keep the dialog's real validation,
        # result_data, SQL UPDATE and follow-up reads.
        def interact(dialog):
            change(dialog)
            dialog._save()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            return dialog.result()

        with patch.object(GameDialog, "exec", interact):
            self.page._edit_game(self.row())
        return self.row()

    def plan(self):
        game = self.row()
        worker = launch._LaunchPrepWorker(game, self.config)
        results = []
        worker.ready.connect(results.append)
        # No physical displays or subprocesses needed.
        with (patch.object(launch, "_hdr_tool_choice", return_value=(False, False)),
              patch.object(launch, "_gamescope_resolution", return_value=(1920, 1080, 60)),
              patch.object(launch, "_gamescope_supports_hdr", return_value=True)):
            worker.run()
        plan = launch_build.new_plan(self.page.lifecycle, game, results[0])
        launch_build.fill_plan(self.page.lifecycle, plan)
        return plan


class DialogTests(DialogCase):
    def test_rating_switch_leaves_edit_game_alone(self):
        sizes = []
        for shown in (True, False):
            self.config["show_rating"] = shown
            dialog = GameDialog(self.config, self.row())
            dialog.show()
            self.assertTrue(dialog._v2_stars.isVisible())
            sizes.append(dialog.size())
            dialog.close()
        self.assertEqual(*sizes)

    def test_single_line_field_heights(self):
        from PyQt6.QtWidgets import QComboBox, QLineEdit, QWidget
        from nago_launcher import icons, theme
        from nago_launcher.widgets import NAGOChoiceBar

        self.addCleanup(self.app.setPalette, self.app.palette())
        self.addCleanup(theme.restyle_app, self.app, self.app.styleSheet())
        icons._load_inter_font()
        theme._apply_stylesheet(self.app, self.config)
        search = QLineEdit()
        search.setObjectName("search")
        search.ensurePolished()
        self.assertEqual(search.sizeHint().height(), theme.FIELD_HEIGHT)

        def check(d):
            d._target_screen = lambda: None
            d._lock_height()
            d.show()
            for page in d._v2_pages:
                d._v2_go(page)
                self.app.processEvents()
                self.assertEqual(d.name_input.height(), theme.FIELD_HEIGHT)
                for field in d.findChildren(QWidget):
                    if not field.isVisible():
                        continue
                    if isinstance(field, NAGOChoiceBar):
                        field = field.bar
                    elif not (isinstance(field, (QComboBox, QLineEdit)) and field.objectName()):
                        continue  # Ignore the borderless editor inside the companion selector.
                    self.assertEqual(field.height(), theme.FIELD_HEIGHT, (page, field))
                    self.assertGreaterEqual(field.height(), field.fontMetrics().height())
        self.edit(check)

    def test_empty_save_locations_follow_backup_availability(self):
        def check(d):
            empty = "No save files found yet."
            backed_up = "No save files found for this game, but backups are available."
            d._bk_set_backup_availability(False)
            d._bk_list_show("rows", [])
            self.assertEqual(d._bk_list_msg.text(), empty)
            d._bk_set_backup_availability(True)
            self.assertEqual(d._bk_list_msg.text(), backed_up)
            d._bk_list_show("msg", "Checking…")
            d._bk_set_backup_availability(True)
            self.assertEqual(d._bk_list_msg.text(), "Checking…")
            d._bk_list_show("rows", [])
            self.assertEqual(d._bk_list_msg.text(), backed_up)
            d._bk_set_backup_availability(False)
            self.assertEqual(d._bk_list_msg.text(), empty)

        self.edit(check)

    def test_save_locations_fit_eight_whole_rows(self):
        from nago_launcher import icons, theme
        from nago_launcher.game_editor import backups

        self.addCleanup(self.app.setPalette, self.app.palette())
        self.addCleanup(theme.restyle_app, self.app, self.app.styleSheet())
        icons._load_inter_font()
        theme._apply_stylesheet(self.app, self.config)

        def check(d):
            d._target_screen = lambda: None
            d._lock_height()
            with (patch.object(backups, "find_ludusavi", return_value="/fixture/ludusavi"),
                  patch.object(d, "_bk_kick_versions"), patch.object(d, "_bk_list_load")):
                d._refresh_backup_card()
                d._v2_go("backup")
                files = [(f"save{i}", 100) for i in range(12)]
                d._bk_list_show("rows", [dict(kind="dir", dir=str(self.root), size=1200,
                                               count=len(files), files=files)])
                view = d._bk_list
                view.expandAll()
                d.show()
                for _ in range(4):
                    self.app.processEvents()
                self.assertEqual(d._v2_pages["backup"].verticalScrollBar().maximum(), 0)
                self.assertEqual(view.viewport().height(), 8 * view.sizeHintForRow(0))
                self.assertGreater(view.verticalScrollBar().maximum(), 0)

                def layout_bounds():
                    return [(w.mapTo(d, QPoint()), w.size()) for w in (
                        d._bk_state_stack, d._bk_source_bar, d._bk_backup_btn,
                        d._bk_restore_btn, d._bk_auto_cb, d._bk_list_stack)]

                initial = layout_bounds()
                for source in (1, 0):
                    d._bk_source_bar.button(source).click()
                    for _ in range(4):
                        self.app.processEvents()
                    self.assertEqual(d._bk_edit_paths_btn.isVisible(), source == 1)
                    self.assertEqual(layout_bounds(), initial)
                    self.assertEqual(view.viewport().height(), 8 * view.sizeHintForRow(0))
        self.edit(check)

    def test_limiter_and_overlay_round_trip_independently_of_limit(self):
        for fps in (60, 0):
            for limiter in FpsLimiter:
                for overlay in (False, True):
                    with self.subTest(limiter=limiter, overlay=overlay, fps=fps):
                        def select(d):
                            combo = d._fps_limit_combo
                            combo.setCurrentIndex(combo.findData(fps))
                            d._limiter_button(limiter).click()
                            d._overlay_cb.setChecked(overlay)
                            self.assertEqual([m for m in FpsLimiter
                                              if d._limiter_button(m).isChecked()], [limiter])
                            self.assertEqual(combo.currentData(), fps)
                            self.assertTrue(combo.isEnabled())
                            self.assertTrue(d._overlay_cb.isEnabled())
                        row = self.edit(select)
                        self.assertEqual((row["fps_limiter"], row["fps_overlay"], row["fps_limit"]),
                                         (int(limiter), int(overlay), fps))
                        reopened = self.edit(lambda d: (
                            self.assertEqual(d._limiter(), limiter),
                            self.assertEqual(d._overlay_cb.isChecked(), overlay)))
                        self.assertEqual(reopened["fps_limiter"], int(limiter))
                        plan = self.plan()
                        env = plan.env
                        cfg = env.get("MANGOHUD_CONFIG", "")
                        self.assertNotIn("DXVK_HUD", env)
                        proton_cap = limiter == FpsLimiter.PROTON and fps
                        self.assertEqual(env.get("DXVK_FRAME_RATE"), str(fps) if proton_cap else None)
                        self.assertEqual(env.get("VKD3D_FRAME_RATE"), str(fps) if proton_cap else None)
                        self.assertEqual("DXVK_CONFIG" in env, bool(proton_cap))
                        mh_cap = limiter == FpsLimiter.MANGOHUD and fps
                        self.assertEqual(plan.mh_on, overlay or bool(mh_cap))
                        self.assertEqual("fps_limit=60" in cfg, bool(mh_cap))
                        self.assertEqual("no_display=1" in cfg, bool(mh_cap) and not overlay)

    def test_legacy_rows_convert_on_start(self):
        token = "DXVK_HUD=fps,frametimes,scale=1.2,opacity=0.8"
        cases = (
            # (old columns, env) -> (limiter, overlay, env)
            (dict(mangohud_enabled=1, proton_fps=1, dxvk_hud_auto=1), token + " FOO=1",
             (2, 1, "FOO=1")),
            (dict(mangohud_enabled=1, proton_fps=0), "FOO=1", (1, 1, "FOO=1")),
            (dict(mangohud_enabled=0, proton_fps=0), "FOO=1", (1, 0, "FOO=1")),
        )
        # The one build with an Off segment saved 0 and kept the limit
        # unapplied: it becomes MangoHud with No FPS cap.
        self.con.execute("UPDATE games SET fps_limiter=0, fps_overlay=1, fps_limit=90")
        self.con.commit()
        db._migrate_fps_split(self.con)
        self.con.commit()
        row = self.row()
        self.assertEqual((row["fps_limiter"], row["fps_overlay"], row["fps_limit"]), (1, 1, 0))
        for cols, env, want in cases:
            with self.subTest(cols=cols):
                sets = ", ".join(f"{k}=?" for k in cols)
                self.con.execute(f"UPDATE games SET fps_limiter=NULL, fps_overlay=NULL, "
                                 f"fps_limit=90, env_vars=?, {sets}", (env, *cols.values()))
                self.con.commit()
                db._migrate_fps_split(self.con)
                self.con.commit()
                row = self.row()
                self.assertEqual((row["fps_limiter"], row["fps_overlay"], row["env_vars"]), want)
                self.edit(lambda d: (
                    self.assertEqual(int(d._limiter()), want[0]),
                    self.assertEqual(d._overlay_cb.isChecked(), bool(want[1])),
                    self.assertEqual(d.env_vars_input.text(), want[2])))

    def test_limiter_never_rewrites_the_env_field(self):
        other = 'NOTE="hello DXVK_HUD=fps world" SAMPLE=a=b'
        def select(d):
            d.env_vars_input.setText(other)
            for m in (FpsLimiter.PROTON, FpsLimiter.MANGOHUD, FpsLimiter.PROTON):
                d._limiter_button(m).click()
                d._overlay_cb.setChecked(not d._overlay_cb.isChecked())
                self.assertEqual(d.env_vars_input.text(), other)
        row = self.edit(select)
        self.assertEqual(row["env_vars"], other)
        self.assertEqual(self.plan().env["NOTE"], "hello DXVK_HUD=fps world")

    def test_global_dxvk_hud_still_reaches_the_game(self):
        self.config["global_env"] = "DXVK_HUD=devinfo"
        row = self.edit(lambda d: d._limiter_button(FpsLimiter.PROTON).click())
        self.assertNotIn("DXVK_HUD", row["env_vars"])
        self.assertEqual(self.plan().env["DXVK_HUD"], "devinfo")

    def test_proton_cap_without_mangohud_installed(self):
        self.binaries.remove("mangohud")
        def select(d):
            self.assertFalse(d._limiter_button(FpsLimiter.MANGOHUD).isEnabled())
            self.assertFalse(d._overlay_cb.isEnabled())
            self.assertFalse(d._fps_limit_combo.isEnabled())
            d._limiter_button(FpsLimiter.PROTON).click()
            self.assertTrue(d._fps_limit_combo.isEnabled())
            d._fps_limit_combo.setCurrentIndex(d._fps_limit_combo.findData(30))
            d._use_wined3d_cb.setChecked(True)
            self.assertFalse(d._limiter_button(FpsLimiter.PROTON).isEnabled())
            self.assertFalse(d._fps_limit_combo.isEnabled())
            d._use_wined3d_cb.setChecked(False)
            self.assertTrue(d._fps_limit_combo.isEnabled())
        self.edit(select)
        p = self.plan()
        self.assertEqual(p.env["DXVK_FRAME_RATE"], "30")
        self.assertNotIn("DXVK_HUD", p.env)
        self.assertFalse(p.mh_on)
        self.assertNotIn("MANGOHUD", p.env)

    def test_hdr_forces_wayland_without_overwriting_user_choice(self):
        def enable(d):
            d._hdr_cb.setChecked(True)
            self.assertTrue(d._use_wayland_cb.isChecked())
            self.assertFalse(d._use_wayland_cb.isEnabled())
        row = self.edit(enable)
        self.assertEqual(row["use_wayland"], 0)
        env = self.plan().env
        for key in ("PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND",
                    "PROTON_ENABLE_HDR", "PROTON_USE_HDR"):
            self.assertEqual(env[key], "1", key)
        self.edit(lambda d: d._hdr_cb.setChecked(False))
        self.assertNotIn("PROTON_ENABLE_WAYLAND", self.plan().env)

    def test_upscale_off_restores_hdr_wayland_constraint(self):
        def toggle(d):
            d._hdr_cb.setChecked(True)
            d._upscale_cb.setChecked(True)
            d._upscale_cb.setChecked(False)
            self.assertTrue(d._hdr_cb.isChecked())
            self.assertTrue(d._use_wayland_cb.isChecked())
            self.assertFalse(d._use_wayland_cb.isEnabled())
        self.assertEqual(self.edit(toggle)["use_wayland"], 0)

    def test_upscale_round_trip_preserves_gamescope_and_hdr(self):
        def enable(d):
            d._use_wayland_cb.setChecked(True)
            d._gamescope_cb.setChecked(True)
            d._hdr_cb.setChecked(True)
            d._upscale_cb.setChecked(True)
            for cb in (d._hdr_cb, d._gamescope_cb, d._use_wayland_cb):
                self.assertFalse(cb.isChecked())
                self.assertFalse(cb.isEnabled())
        row = self.edit(enable)
        for key in ("hdr_enabled", "use_wayland", "gamescope_enabled", "upscale_enabled"):
            self.assertEqual(row[key], 1, key)
        p = self.plan()
        self.assertFalse(p.gamescope_active)
        self.assertFalse(p.prep["hdr_will_fire"])
        self.assertEqual(p.env["PROTON_ENABLE_WAYLAND"], "0")
        self.assertNotIn("DXVK_HDR", p.env)
        self.assertNotIn("PROTON_ENABLE_HDR", p.env)

        def restore(d):
            d._upscale_cb.setChecked(False)
            for cb in (d._gamescope_cb, d._hdr_cb, d._use_wayland_cb):
                self.assertTrue(cb.isChecked())
                self.assertTrue(cb.isEnabled())
        self.edit(restore)
        p = self.plan()
        self.assertEqual(p.cmd[0], "/fixture/gamescope")
        self.assertIn("--hdr-enabled", p.cmd)
        self.assertEqual(p.env["DXVK_HDR"], "1")
        self.assertEqual(p.env["PROTON_USE_WAYLAND"], "0")

    def test_system_wine_restrictions_survive_display_changes(self):
        dialog = GameDialog(self.config, self.row())
        self.addCleanup(dialog.reject)
        dialog._hdr_cb.setChecked(True)
        with patch.object(dialog.proton_selector, "selected_path",
                          return_value=SYSTEM_WINE_SENTINEL):
            dialog._on_type_change(dialog.type_combo.currentIndex())
            dialog._upscale_cb.setChecked(True)
            dialog._upscale_cb.setChecked(False)
            for cb in (dialog._hdr_cb, dialog._no_fsync_cb,
                       dialog._no_ntsync_cb, dialog._fsr4_cb, dialog._limiter_button(FpsLimiter.PROTON)):
                self.assertFalse(cb.isEnabled())
        dialog._sync_wine_toggle_state()
        self.assertTrue(dialog._hdr_cb.isEnabled())
        self.assertTrue(dialog._hdr_cb.isChecked())

    def test_missing_tools_preserve_disabled_preferences(self):
        self.con.execute("UPDATE games SET fps_limiter=1, fps_overlay=1, gamescope_enabled=1, "
                         "upscale_enabled=1, fps_limit=60")
        self.con.commit()
        self.binaries.difference_update({"mangohud", "upscale", "gamescope"})

        def inspect(d):
            self.assertFalse(d._limiter_button(FpsLimiter.MANGOHUD).isEnabled())
            for cb in (d._gamescope_cb, d._upscale_cb, d._overlay_cb):
                self.assertFalse(cb.isEnabled())
                self.assertFalse(cb.isChecked())
        row = self.edit(inspect)
        for key in ("fps_limiter", "fps_overlay", "gamescope_enabled", "upscale_enabled"):
            self.assertEqual(row[key], 1, key)
        self.assertEqual(row["fps_limit"], 60)

    def test_saved_switches_global_and_game_overrides(self):
        self.config["global_env"] = "CUSTOM=global\nPROTON_NO_FSYNC=0\nWINEPREFIX=/wrong"
        def change(d):
            d._sdl_cb.setChecked(True)
            d._no_fsync_cb.setChecked(True)
            d._no_ntsync_cb.setChecked(True)
            d._use_wow64_cb.setChecked(True)
            d._use_gstreamer_cb.setChecked(True)
            d._limiter_button(FpsLimiter.MANGOHUD).click()
            d._fps_limit_combo.setCurrentIndex(d._fps_limit_combo.findData(60))
            d.env_vars_input.setText('CUSTOM="two words" PROTON_NO_FSYNC=1 PROTONPATH=/wrong')
            d.launch_args_input.setText('--name "Game Name"')
        row = self.edit(change)
        self.assertEqual(row["playtime_minutes"], 42)
        self.assertEqual(row["video_decode_mode"], "winegstreamer")
        p = self.plan()
        self.assertEqual(p.cmd[-2:], ["--name", "Game Name"])
        self.assertCountEqual(p.blocked, ["WINEPREFIX", "PROTONPATH"])
        self.assertEqual(p.env["CUSTOM"], "two words")
        for key in ("PROTON_USE_SDL", "PROTON_NO_FSYNC", "PROTON_NO_NTSYNC",
                    "PROTON_USE_WOW64", "PROTON_MEDIA_FORCE_GST", "MANGOHUD"):
            self.assertEqual(p.env[key], "1", key)
        self.assertEqual(p.env["PROTON_USE_NTSYNC"], "0")
        self.assertIn("fps_limit=60", p.env["MANGOHUD_CONFIG"])
        self.assertIn("no_display", p.env["MANGOHUD_CONFIG"])

    def build(self, name, script="", video=None):
        """A Proton build on disk. video: the DLL Wine opens videos with."""
        folder = self.root / name
        (folder / "files/lib/wine/x86_64-windows").mkdir(parents=True)
        (folder / "proton").write_text(script)
        if video is not None:
            (folder / "files/lib/wine/x86_64-windows/mfsrcsnk.dll").write_bytes(video)
        return str(folder)

    def fixes(self, build, **saved):
        dialog = GameDialog(self.config, dict(self.row(), **saved))
        self.addCleanup(dialog.reject)
        change = patch.object(dialog.proton_selector, "selected_path", return_value=build)
        change.start()
        self.addCleanup(change.stop)
        dialog._sync_wine_toggle_state()
        return dialog

    def test_fixes_follow_what_the_proton_build_supports(self):
        new_ge = self.build("GE-new", "PROTON_USE_SDL PROTON_NO_D7VK", b"no switch")
        cachy = self.build("cachy", "PROTON_USE_SDL", b"PROTON_MEDIA_FORCE_GST")
        valve = self.build("valve", "", b"no switch")

        d = self.fixes(new_ge, video_decode_mode="winegstreamer")
        self.assertFalse(d._use_gstreamer_cb.isEnabled())
        self.assertFalse(d._use_gstreamer_cb.isChecked())
        self.assertTrue(d._gstreamer_wanted)            # shown off, still saved
        self.assertTrue(d._sdl_cb.isEnabled())
        self.assertTrue(d._legacy_dx_cb.isChecked())    # the build does it itself
        self.assertEqual(d._legacy_dx_wanted, 0)
        d._legacy_dx_cb.toggle()
        self.assertEqual(d._legacy_dx_wanted, -1)
        d._legacy_dx_cb.toggle()
        self.assertEqual(d._legacy_dx_wanted, 0)

        d = self.fixes(cachy, video_decode_mode="winegstreamer")
        self.assertTrue(d._use_gstreamer_cb.isEnabled() and d._use_gstreamer_cb.isChecked())
        self.assertFalse(d._legacy_dx_cb.isChecked())
        d._legacy_dx_cb.toggle()
        self.assertEqual(d._legacy_dx_wanted, 1)

        d = self.fixes(valve, sdl_input=1)
        self.assertFalse(d._sdl_cb.isEnabled() or d._sdl_cb.isChecked())
        self.assertTrue(d._sdl_wanted)
        d._on_type_change(d.type_combo.currentIndex())  # must not switch it back on
        self.assertFalse(d._sdl_cb.isEnabled())

        d = self.fixes("GE-Proton")                     # not downloaded yet: can't tell
        self.assertTrue(d._use_gstreamer_cb.isEnabled() and d._sdl_cb.isEnabled())

    def test_legacy_directx_off_reaches_the_launch(self):
        for value, sent, left_out in ((-1, "PROTON_NO_D7VK", "PROTON_USE_D7VK"),
                                      (1, "PROTON_USE_D7VK", "PROTON_NO_D7VK")):
            self.con.execute("UPDATE games SET legacy_dx=?", (value,))
            self.con.commit()
            env = self.plan().env
            self.assertEqual(env[sent], "1")
            self.assertNotIn(left_out, env)
        self.con.execute("UPDATE games SET legacy_dx=0")
        self.con.commit()
        self.assertFalse([key for key in self.plan().env if "D7VK" in key or "D8VK" in key])

    def test_fix_descriptions_are_not_cut_off(self):
        from PyQt6.QtGui import QFontMetrics
        from PyQt6.QtWidgets import QApplication
        from nago_launcher.widgets_base import NAGOCheckBox
        for kind, page in (("proton", "proton"), ("steam", "launch")):
            game = self.row()
            if kind == "steam":
                game.update(game_type="steam", exe_path="123")
            d = GameDialog(self.config, game)
            d.show()
            d._v2_go(page)
            d.resize(d.minimumSize())
            QApplication.processEvents()
            boxes = [b for b in d._v2_stack.currentWidget().findChildren(NAGOCheckBox)
                     if b.isVisible() and b._desc]
            self.assertGreaterEqual(len(boxes), 6)
            for box in boxes:
                metrics = QFontMetrics(box._switch_fonts()[1])
                room = box.width() - box._SW_W - box._SW_GAP
                for text in (box._desc, "Not in this Proton"):
                    self.assertLessEqual(metrics.horizontalAdvance(text), room, (kind, text))
            d.reject()

    def test_steam_edit_shows_appid_once_with_graphics_footer(self):
        from PyQt6.QtWidgets import QApplication, QLabel, QPushButton
        for appid in ("123", "456"):  # Installed and missing from Steam.
            game = dict(self.row(), game_type="steam", exe_path=appid,
                        dx_key=graphics._DX_RULES, dx_seen="dx12", dx_last="dx12")
            dialog = GameDialog(self.config, game)
            dialog.show()
            dialog._v2_go("game")
            page = dialog._v2_stack.currentWidget()
            page.setFixedSize(544, 302)
            QApplication.processEvents()
            labels = [label.text() for label in page.findChildren(QLabel) if label.isVisible()]
            self.assertNotIn("Steam game", labels)
            self.assertNotIn("Store page", labels)
            self.assertFalse(dialog.store_url_input.isVisible())
            self.assertIn("Managed by Steam", labels)
            self.assertNotIn("Open folder", [b.text() for b in page.findChildren(QPushButton)])
            self.assertEqual(sum(f"appid {appid}" in text for text in labels), 1)
            self.assertIn(f"appid {appid}", dialog._steam_name_lbl.text())
            self.assertEqual(page.verticalScrollBar().maximum(), 0)
            dialog.reject()

    def test_display_cards_missing_steam_folder_and_tab_switching(self):
        from nago_launcher import theme
        self.addCleanup(self.app.setPalette, self.app.palette())
        self.addCleanup(theme.restyle_app, self.app, self.app.styleSheet())
        theme._apply_stylesheet(self.app, self.config)
        self.replace(graphics, "_resolve_game_folder", return_value="")
        dialog = GameDialog(self.config, dict(self.row(), game_type="steam", exe_path="456", install_dir=""))
        self.addCleanup(dialog.reject)
        dialog._target_screen = lambda: None
        dialog._lock_height()
        dialog.show()
        for key in ("launch", "display", "launch", "game", "display"):
            dialog._v2_go(key)
            # Twice: the first pass after show() still has the height of the
            # 800 px test screen.
            self.app.processEvents()
            self.app.processEvents()
            pane = dialog._v2_pages[key]
            if key != "display":
                # Game's cards take the shared panel's place too.
                self.assertEqual(pane.viewport().width(), 578 if key == "game" else 544)
                continue
            self.assertTrue(dialog._support_card.isHidden())
            self.assertEqual(pane.verticalScrollBar().maximum(), 0)
            card = dialog._opti_warn_lbl.parentWidget()
            self.assertTrue(card.isAncestorOf(dialog._opti_patcher_cb))
            self.assertTrue(card.isAncestorOf(dialog._opti_cb))

    def test_steam_options_are_saved_separately_from_handoff(self):
        self.con.execute("UPDATE games SET game_type='steam', exe_path='123'")
        self.con.commit()
        def configure(d):
            d._st_gamescope.setChecked(True)
            d._st_hdr.setChecked(True)
            d._st_mangohud.setChecked(True)
            d._st_fps_combo.setCurrentIndex(d._st_fps_combo.findData(60))
            d._st_env_input.setText("MANGOHUD_CONFIG=gpu_temp CUSTOM=1")
            d._st_args_input.setText("-windowed")
        row = self.edit(configure)
        self.assertEqual(json.loads(row["steam_opts"])["fps_limit"], 60)
        reopened = GameDialog(self.config, row)
        line = reopened._st_output.toPlainText()
        self.assertEqual(line.count("%command%"), 1)
        self.assertEqual(line.count("MANGOHUD_CONFIG="), 1)
        for text in ("DXVK_HDR=1", "PROTON_ENABLE_WAYLAND=0", "gpu_temp", "fps_limit=60",
                     "CUSTOM=1", "--hdr-enabled -- mangohud %command% -windowed"):
            self.assertIn(text, line)
        self.assertEqual(self.plan().cmd, ["/fixture/steam", "steam://rungameid/123"])

    def test_installer_must_finish_before_save_or_cancel(self):
        from nago_launcher import prefix_install
        profile.merge_save_config({"prefixes_path": str(self.root)})
        d = GameDialog(self.config)
        d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
        source = prefix_install.create_pending_prefix("Untitled")
        d._tmp_prefix_path = source
        d._tmp_prefix_identity = prefix_install.pending_identity(source)
        exe = source / "drive_c" / "New.exe"
        exe.parent.mkdir()
        exe.touch()
        d._install_dir_input.setText(str(exe.parent))
        d.exe_input.setText(str(exe))
        d.name_input.setPlainText("New")
        with (patch.object(d, "_run_in_prefix_worker", Mock(), create=True),
              patch.object(game_dialog.NAGOMessageBox, "warning") as warn):
            d._save()
            d.reject()
            self.assertEqual(warn.call_count, 2)
            self.assertTrue(exe.exists())
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        self.add_dialog(d)
        row = db.db_get_game(self.game_id)
        target = self.root / f"New@{self.game_id}"
        self.assertEqual(row["prefix_path"], str(target))
        self.assertEqual(row["exe_path"], str(target / "drive_c" / "New.exe"))
        self.assertFalse(source.exists())

    def test_new_game_umu_default_survives_reopen(self):
        exe = self.root / "New.exe"
        exe.touch()
        d = GameDialog(self.config)
        d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
        d._install_dir_input.setText(str(self.root))
        d.exe_input.setText(str(exe))
        d.name_input.setPlainText("New")
        selector = d.proton_selector.combo
        selector.setCurrentIndex(selector.findData(launch_build.UMU_DEFAULT_SENTINEL))
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(d.result_data["proton_path"], launch_build.UMU_DEFAULT_SENTINEL)
        self.add_dialog(d)
        self.edit(lambda dialog: self.assertEqual(
            dialog.proton_selector.selected_path(), launch_build.UMU_DEFAULT_SENTINEL))
        plan = self.plan()
        self.assertIn(str(exe), plan.cmd)
        self.assertNotIn("PROTONPATH", plan.env)

    def add_dialog(self, dialog):
        # Exercise the production INSERT, avoiding desktop integration and artwork.
        host = Mock(config=self.config)
        host.library_page = self.page
        host.tools_page._all_games = []
        host.tools_page._cards = {}
        host.tools_page._game_cats = {}
        self.replace(self.page, "_make_card")
        with (patch.object(main_window, "GameDialog", return_value=dialog),
              patch.object(dialog, "exec", return_value=dialog.result())):
            main_window.MainWindow._add_game(host)
        self.game_id = self.con.execute("SELECT MAX(id) FROM games").fetchone()[0]

    def test_add_and_restart_preserves_frame_limit_and_env(self):
        settings = settings_page.SettingsPage(self.config)
        settings._add_env_row("GAME_MODE", "global")
        settings._add_env_row("SAMPLE", "a=b")
        settings._save()
        self.config = profile.load_config()
        d = GameDialog(self.config)
        d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
        d._install_dir_input.setText(str(self.root))
        exe = self.root / "Frame Test.exe"
        exe.touch()
        d.exe_input.setText(str(exe))
        d.name_input.setPlainText("New")
        d._limiter_button(FpsLimiter.MANGOHUD).click()
        d._fps_limit_combo.setCurrentIndex(d._fps_limit_combo.findData(90))
        d.env_vars_input.setText("GAME_MODE=local")
        d._save()
        self.add_dialog(d)
        self.assertEqual(self.game_id, 2)
        profile._config_cache = None
        self.config = profile.load_config()
        self.page = LibraryPage(self.config)
        row = self.row()
        self.assertEqual((row["fps_limit"], row["fps_limiter"], row["fps_overlay"]), (90, 1, 0))
        reopened = GameDialog(self.config, row)
        self.assertTrue(reopened._limiter_button(FpsLimiter.MANGOHUD).isChecked())
        self.assertEqual(reopened._fps_limit_combo.currentData(), 90)
        p = self.plan()
        self.assertEqual(p.env["GAME_MODE"], "local")
        self.assertEqual(p.env["SAMPLE"], "a=b")
        self.assertEqual(p.env["MANGOHUD"], "1")
        self.assertIn("fps_limit=90", p.env["MANGOHUD_CONFIG"])

    def test_cancel_add_and_edit(self):
        original = self.row()
        d = GameDialog(self.config)
        d.name_input.setPlainText("Discard")
        d.reject()
        self.add_dialog(d)
        self.assertEqual(self.game_id, 1)

        def cancel(dialog):
            dialog._no_fsync_cb.setChecked(True)
            dialog.env_vars_input.setText("DISCARD=1")
            dialog.reject()
            return dialog.result()

        with patch.object(GameDialog, "exec", cancel):
            self.page._edit_game(original.copy())
        self.assertEqual(self.row(), original)

    def test_import_from_launcher_utility_borrows_its_prefix(self):
        from launcher_fixture import ROCKSTAR_EXE, make_launcher_prefix
        from nago_launcher.proton import _COMBO_DETAIL_ROLE
        pfx = make_launcher_prefix(self.root / "Rockstar@9")
        cur = self.con.execute(
            "INSERT INTO games(name,game_type,exe_path,is_tool,prefix_path,prefix_owned,proton_path) "
            "VALUES ('Rockstar Games Launcher','proton',?,1,?,1,'GE-Proton')",
            (str(pfx / ROCKSTAR_EXE), str(pfx)))
        self.con.commit()
        value = f"utility:{cur.lastrowid}"
        from nago_launcher.game_editor import general
        self.replace(general, "_is_steam_installed", return_value=True)

        def pick(d, name):
            rows = {d._v2a_list.item(r).text(): r for r in range(d._v2a_list.count())}
            d._v2a_list.setCurrentRow(rows[name])
            self.assertEqual(d.name_input.toPlainText(), name)
            return rows

        d = GameDialog(self.config)
        d._v2a_go("import")
        combo = d._v2a_src_combo
        i = combo.findData(value)
        self.assertGreater(i, 0)
        self.assertEqual(combo.itemText(i), "Rockstar Games Launcher")
        self.assertEqual(combo.itemData(i, _COMBO_DETAIL_ROLE), "5 games")
        self.assertFalse(combo.itemIcon(i).isNull())
        # Apps first, then a divider, then launcher Utilities.
        self.assertIsNone(combo.itemData(i - 1))
        combo.setCurrentIndex(i)
        self.assertEqual(d._v2a_source(), value)
        self.assertEqual(d._v2a_count.text(), "5 games to import")
        self.assertEqual(d._v2a_pill.text(), "Rockstar")
        pick(d, "Red Dead Redemption 2")
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        self.add_dialog(d)
        row = self.row()
        self.assertEqual((row["game_type"], row["is_tool"], row["umu_store"]), ("proton", 0, "none"))
        self.assertTrue(row["exe_path"].endswith("Red Dead Redemption 2/RDR2.exe"))
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(pfx), 0))
        self.assertEqual(row["proton_path"], "GE-Proton")
        self.assertEqual(profile.read_config("last_import_source"), value)

        # The next Add opens on the same launcher; GOG games keep the GOG type
        # and the one already added can't be picked again.
        d = GameDialog(self.config)
        d._v2a_go("import")
        self.assertEqual(d._v2a_source(), value)
        rows = pick(d, "The Witcher 3: Wild Hunt")
        self.assertEqual(d._v2a_list.item(rows["Red Dead Redemption 2"]).flags(), Qt.ItemFlag.NoItemFlags)
        # A game imported earlier through its own launcher is still in the library.
        folder = pfx / "drive_c/GOG Games/Witcher 3"
        d._v2a_append_games(value, [{"name": "Older import", "source": "witcher3.exe",
                                     "exe_path": str(folder / "bin/x64/witcher3.exe"),
                                     "registered_exe": "/old/REDprelauncher.exe"}],
                            (set(), {"/old/REDprelauncher.exe"}, set()), False)
        older = d._v2a_list.takeItem(d._v2a_list.count() - 1)
        self.assertEqual(older.flags(), Qt.ItemFlag.NoItemFlags)
        d._save()
        self.add_dialog(d)
        row = self.row()
        self.assertEqual((row["game_type"], row["umu_store"]), ("gog", "gog"))
        self.assertEqual((row["prefix_path"], row["prefix_owned"]), (str(pfx), 0))

    def test_add_utility_has_no_launcher_import(self):
        d = GameDialog(self.config, as_tool=True)
        self.assertEqual(d._launcher_utils, [])

    def test_add_tool_keeps_shared_prefix_unowned(self):
        shared = self.root / "shared"
        shared.mkdir()
        exe = self.root / "Utility.exe"
        exe.touch()
        d = GameDialog(self.config, as_tool=True)
        d.type_combo.setCurrentIndex(d.type_combo.findData("proton"))
        d.exe_input.setText(str(exe))
        d.name_input.setPlainText("Utility")
        d._prefix_combo.setCurrentIndex(d._add_or_select_custom_prefix(str(shared)))
        d._save()
        self.assertEqual(d.result(), QDialog.DialogCode.Accepted)
        self.add_dialog(d)
        row = self.row()
        self.assertEqual(row["is_tool"], 1)
        self.assertEqual(row["prefix_path"], str(shared))
        self.assertEqual(row["prefix_owned"], 0)

    def test_selected_prefix_cleanup_waits_for_successful_save(self):
        import sqlite3
        from nago_launcher.prefix_install import create_pending_prefix, pending_identity
        profile.merge_save_config({"prefixes_path": str(self.root)})
        pending = create_pending_prefix("Utility")
        shared = self.root / "shared"
        shared.mkdir()
        exe = self.root / "Utility.exe"
        exe.touch()
        dialog = GameDialog(self.config, as_tool=True)
        dialog.type_combo.setCurrentIndex(dialog.type_combo.findData("proton"))
        dialog._tmp_prefix_path = pending
        dialog._tmp_prefix_identity = pending_identity(pending)
        dialog.exe_input.setText(str(exe))
        dialog.name_input.setPlainText("Utility")
        dialog._prefix_combo.setCurrentIndex(dialog._add_or_select_custom_prefix(str(shared)))
        with (patch.object(saving, "NAGOMessageBox") as prompt,
              patch.object(saving, "trash_temp_prefix") as trash):
            prompt.return_value.result_label.return_value = "Use Selected"
            dialog._save()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            with (patch.object(main_window, "insert_entry", side_effect=sqlite3.IntegrityError),
                  patch.object(main_window.NAGOMessageBox, "critical") as error):
                self.add_dialog(dialog)
                error.assert_called_once()
            trash.assert_not_called()
            self.add_dialog(dialog)
            self.assertEqual(self.row()["prefix_path"], str(shared))
            trash.assert_called_once_with(dialog, pending)

    def test_only_steam_builds_launch_options_and_switching_preserves_them(self):
        add = GameDialog(self.config)
        edit = GameDialog(self.config, self.row())
        self.assertFalse(hasattr(add, "_st_output"))
        self.assertFalse(hasattr(edit, "_st_output"))
        self.assertFalse(hasattr(add, "_pt_stat_widget"))
        self.assertEqual(edit._pt_minutes_staged, 42)
        add.type_combo.setCurrentIndex(add.type_combo.findData("steam"))
        output = add._st_output
        add._st_args_input.setText("-windowed")
        add.type_combo.setCurrentIndex(add.type_combo.findData("proton"))
        add.type_combo.setCurrentIndex(add.type_combo.findData("steam"))
        self.assertIs(add._st_output, output)
        self.assertIn("%command% -windowed", output.toPlainText())

    def test_missing_steam_game_preserves_id_and_custom_name(self):
        # The detected list contains a different game. Saving must keep the original ID.
        game = dict(self.row(), game_type="steam", exe_path="999", name="My title")
        dialog = GameDialog(self.config, game)
        self.assertEqual(dialog.steam_combo.currentData(), "999")
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.result_data["exe_path"], "999")
        self.assertEqual(dialog.result_data["name"], "My title")

    def test_gog_browse_chooses_runtime_from_executable(self):
        self.replace(sources, "find_all_gog_games", return_value=[])
        script = self.root / "start.sh"
        script.touch()
        for exe, runtime, store in [(script, "native", "none"), (self.exe, "gog", "gog")]:
            with self.subTest(runtime=runtime):
                game = dict(self.row(), game_type="gog", exe_path=str(exe))
                dialog = GameDialog(self.config, game)
                dialog.use_comet_chk.setChecked(True)
                dialog._save()
                self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
                data = dialog.result_data
                self.assertEqual(data["game_type"], runtime)
                self.assertEqual(data["umu_store"], store)
                self.assertEqual(data["use_comet"], int(runtime == "gog"))
                if runtime == "native":
                    self.assertEqual(data["proton_path"], "")

    def test_cancel_prefix_mismatch_leaves_installer_files_and_art_intact(self):
        temp = self.root / "new-prefix"
        temp.mkdir()
        shared = self.root / "shared"
        shared.mkdir()
        exe = temp / "utility.exe"
        exe.write_bytes(b"fixture")
        dialog = GameDialog(self.config, as_tool=True)
        dialog._tmp_prefix_path = temp
        dialog.exe_input.setText(str(exe))
        dialog.name_input.setPlainText("Utility")
        dialog._prefix_combo.setCurrentIndex(dialog._add_or_select_custom_prefix(str(shared)))
        with (patch.object(saving, "NAGOMessageBox") as prompt,
              patch.object(dialog, "_commit_art") as art):
            prompt.return_value.exec.return_value = False
            dialog._save()
            prompt.assert_called_once()
            self.assertEqual(prompt.call_args.args[1], "Prefix Mismatch")
            art.assert_not_called()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog._tmp_prefix_path, temp)
        self.assertEqual(exe.read_bytes(), b"fixture")
        self.assertTrue(shared.is_dir())

    def test_duplicate_add_stops_before_collecting_settings(self):
        dialog = GameDialog(self.config)
        dialog.name_input.setPlainText("Duplicate")
        dialog.exe_input.setText(str(self.exe))
        dialog._install_dir_input.setText(str(self.root))
        with (patch.object(saving.NAGOMessageBox, "warning") as warn,
              patch.object(saving, "collect") as collect):
            dialog._save()
            self.assertEqual(warn.call_args.args[1], "Duplicate Game")
            collect.assert_not_called()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)


class DeletedProtonTests(DialogCase):
    """A deleted build shows as Missing only where the entry itself saved it."""

    def missing_rows(self, dialog):
        from nago_launcher.proton import _COMBO_DETAIL_ROLE
        combo = dialog.proton_selector.combo
        return [combo.itemText(i) for i in range(combo.count())
                if "missing" in str(combo.itemData(i, _COMBO_DETAIL_ROLE) or "")]

    def test_add_game_never_inherits_a_deleted_default(self):
        gone = str(self.root / "compatibilitytools.d" / "Wineland-11.0")
        profile.merge_save_config({"default_proton": gone})
        self.config = profile.load_config()
        d = GameDialog(self.config)
        self.addCleanup(d.reject)
        self.assertEqual(self.missing_rows(d), [])
        self.assertEqual(d.proton_selector.selected_path(), "GE-Proton")

    def test_edit_game_still_shows_its_own_deleted_build(self):
        gone = str(self.root / "compatibilitytools.d" / "Wineland-11.0")
        self.con.execute("UPDATE games SET proton_path=? WHERE id=1", (gone,))
        self.con.commit()
        d = GameDialog(self.config, self.row())
        self.addCleanup(d.reject)
        self.assertEqual(len(self.missing_rows(d)), 1)
        self.assertEqual(d.proton_selector.selected_path(), gone)
