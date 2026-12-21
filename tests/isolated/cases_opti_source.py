"""OptiScaler per game (Off / NAGO / Proton) and its stable / nightly channel."""
from unittest.mock import patch
from pathlib import Path

from nago_launcher import config as profile, db, optiscaler
import cases_dialog
from profile_case import ProfileCase


def _install(channel: str, tag: str):
    """A fake installed build of a channel."""
    d = optiscaler._CHANNELS[channel]["home"] / tag
    d.mkdir(parents=True, exist_ok=True)
    (d / "OptiScaler.dll").write_bytes(b"dll")
    (d / "OptiScaler.ini").write_text("[Log]\nLogToFile=auto\n")
    profile.merge_save_config({optiscaler._CHANNELS[channel]["key"]: tag})
    return d


class ChannelTests(ProfileCase):
    def setUp(self):
        super().setUp()
        for ch in optiscaler._CHANNELS.values():
            self.addCleanup(lambda h=ch["home"]: __import__("shutil").rmtree(h, True))

    def test_chosen_channel_else_the_other_one(self):
        self.assertIsNone(optiscaler.optiscaler_installed_dir())
        stable = _install("stable", "v0.9.5")
        profile.merge_save_config({"optiscaler_channel": "nightly"})
        # Nightly picked but not downloaded yet: games stay on stable.
        self.assertEqual(optiscaler.optiscaler_installed_dir(), stable)
        self.assertEqual(optiscaler.get_optiscaler_version(), "")
        nightly = _install("nightly", "v10.0.0-pre1_20261217_ce7aba6e")
        self.assertEqual(optiscaler.optiscaler_installed_dir(), nightly)
        self.assertEqual(optiscaler.get_optiscaler_version("stable"), "v0.9.5")

    def test_newest_nightly_by_date_named_after_its_archive(self):
        def rel(day, pre=True, draft=False):
            return {"tag_name": f"nightly-202612{day}", "prerelease": pre, "draft": draft,
                    "published_at": f"2026-12-{day}T04:05:36Z",
                    "assets": [{"name": f"OptiScaler_v10.0.0-pre1_202612{day}_abc123.7z",
                                "browser_download_url": f"https://x/{day}.7z",
                                "digest": "sha256:00"}]}
        listing = [rel("15"), rel("17"), rel("18", draft=True), rel("16")]
        resp = patch.object(optiscaler, "_requests").start()
        self.addCleanup(patch.stopall)
        resp.return_value.get.return_value.json.return_value = listing
        tag, url, _ = optiscaler._latest_release("nightly")
        self.assertEqual((tag, url), ("v10.0.0-pre1_20261217_abc123", "https://x/17.7z"))
        # Stable never takes a pre-release.
        self.assertEqual(optiscaler._latest_release("stable"), ("", "", ""))
        self.assertEqual(optiscaler.optiscaler_version_label(tag), "v10.0.0-pre1 · 2026-12-17")

    def test_old_builds_go_but_one_a_running_game_uses_stays(self):
        home = optiscaler._CHANNELS["nightly"]["home"]
        for t in ("old", "running", "new"):
            _install("nightly", t)
        with patch.object(optiscaler, "_load_state", return_value={"7": {"version": "running"}}):
            optiscaler._prune_old_versions("new", home)
        self.assertEqual(sorted(p.name for p in home.iterdir()), ["new", "running"])


class RouteTests(ProfileCase):
    def test_each_game_picks_its_own_copy(self):
        with patch.object(optiscaler, "optiscaler_installed_dir", return_value=None):
            self.assertEqual(optiscaler.optiscaler_route("winmm.dll"),
                             ("proton", "NAGO's OptiScaler isn't installed"))
        with patch.object(optiscaler, "optiscaler_installed_dir", return_value="x"):
            self.assertEqual(optiscaler.optiscaler_route("winmm.dll")[0], "nago")
            self.assertEqual(optiscaler.optiscaler_route("dxgi.dll+proton"), ("proton", ""))

    def test_global_proton_choice_moves_onto_each_game_once(self):
        db.init_db()
        con = self.connect()
        con.executemany("INSERT INTO games(name,exe_path,game_type,optiscaler_dll) VALUES (?,?,?,?)",
                        [("A", "/a.exe", "proton", "winmm.dll+optipatcher"),
                         ("B", "/b.exe", "proton", ""),
                         ("C", "/c.exe", "proton", "dxgi.dll+proton")])
        con.commit()
        profile.merge_save_config({"optiscaler_manager": "proton"})
        db.init_db()
        db.init_db()
        rows = dict(con.execute("SELECT name, optiscaler_dll FROM games").fetchall())
        self.assertEqual(rows, {"A": "winmm.dll+optipatcher+proton", "B": "",
                                "C": "dxgi.dll+proton"})
        self.assertEqual(profile.read_config("optiscaler_manager"), "nago")


class EditDialogTests(cases_dialog.DialogCase):
    def show_display(self, d):
        d.resize(900, 760)
        d._v2_go("display")
        d.show()
        self.app.processEvents()

    def test_selector_lines_up_with_the_fps_selector(self):
        # Overlay switch + Frame limiter (two segments) span OptiScaler's
        # three-segment selector: outer edges and height match.
        def check(d):
            # The real height: a shorter dialog shows a scrollbar, which takes
            # 14 px of the width this row needs. And the real font: Inter is
            # wider than the test default, which once hid the switch label being clipped.
            from nago_launcher import theme
            palette = self.app.palette()
            theme._apply_stylesheet(self.app, profile.load_config())
            self.addCleanup(self.app.setPalette, palette)
            self.addCleanup(theme.restyle_app, self.app, "")
            d._target_screen = lambda: None
            d._lock_height()
            d._v2_go("display")
            d.show()
            self.app.processEvents()
            fps, sw, opti = d._fps_limiter, d._overlay_cb, d._opti_mode
            x = lambda w: w.mapTo(d, w.rect().topLeft()).x()
            self.assertEqual(x(sw), x(opti))
            self.assertEqual(fps.height(), opti.height())
            self.assertEqual(x(fps) + fps.width(), x(opti) + opti.width())
            # The switch comes first, then the bar.
            self.assertLess(x(sw) + sw.width(), x(fps))
            # Switch and bar share a vertical middle.
            y = lambda w: w.mapTo(d, w.rect().center()).y()
            self.assertLessEqual(abs(y(sw) - y(fps)), 1)
            # "MangoHud" and "Show" both fit without clipping.
            for w in (fps.button(0), sw):
                self.assertGreaterEqual(w.width(), w.sizeHint().width(), w)
            for x, y in ((d._fps_limit_combo, d._opti_dll_combo),):
                self.assertEqual((x.mapTo(d, x.rect().topLeft()).x(), x.width(), x.height()),
                                 (y.mapTo(d, y.rect().topLeft()).x(), y.width(), y.height()))
        self.edit(check)

    def test_proton_limits_the_pick_and_nago_gets_it_back(self):
        def to_proton(d):
            self.show_display(d)
            self.assertEqual(d._opti_mode.current(), d._OPTI_OFF)
            self.assertFalse(d._opti_dll_combo.isEnabled())
            d._opti_mode.button(d._OPTI_NAGO).click()
            combo = d._opti_dll_combo
            combo.setCurrentIndex(combo.findData("asi:auto"))
            d._opti_patcher_cb.setChecked(True)
            d._opti_mode.button(d._OPTI_PROTON).click()
            self.assertEqual(combo.currentData(), "dxgi.dll")
            self.assertEqual(combo.proton_names, optiscaler.PROTON_OPTISCALER_NAMES)
            self.assertFalse(d._opti_patcher_cb.isEnabled())
            self.assertFalse(d._opti_ini_edit_btn.isEnabled())
        row = self.edit(to_proton)
        self.assertEqual(row["optiscaler_dll"], "dxgi.dll+proton")
        with patch.object(optiscaler, "optiscaler_installed_dir", return_value="x"):
            env = self.plan().env
        self.assertEqual((env.get("PROTON_USE_OPTISCALER"), env.get("PROTON_OPTISCALER_NAME")),
                         ("1", "dxgi.dll"))

        def back_to_nago(d):
            self.show_display(d)
            self.assertEqual(d._opti_mode.current(), d._OPTI_PROTON)
            combo = d._opti_dll_combo
            combo.setCurrentIndex(combo.findData("asi:auto"))   # held while on Proton
            d._opti_mode.button(d._OPTI_PROTON).click()
            d._opti_mode.button(d._OPTI_NAGO).click()
            self.assertIsNone(combo.proton_names)
            self.assertTrue(d._opti_patcher_cb.isEnabled())
            d._opti_patcher_cb.setChecked(True)
        self.assertEqual(self.edit(back_to_nago)["optiscaler_dll"], "asi:auto+optipatcher")

    def test_system_wine_disables_proton_without_erasing_it(self):
        from nago_launcher.gog import SYSTEM_WINE_SENTINEL
        self.con.execute("UPDATE games SET is_tool=1, optiscaler_dll='winmm.dll+proton'")
        self.con.commit()

        def check(d):
            self.show_display(d)
            selector = d.proton_selector.combo
            proton = d._opti_mode.button(d._OPTI_PROTON)
            wine = selector.findData(SYSTEM_WINE_SENTINEL)
            self.assertGreaterEqual(wine, 0)
            original = selector.currentIndex()
            selector.setCurrentIndex(wine)
            self.assertFalse(proton.isEnabled())
            self.assertFalse(d._opti_dll_combo.isEnabled())
            self.assertIn("System Wine", d._opti_warn_lbl.text())
            selector.setCurrentIndex(original)
            self.assertTrue(proton.isEnabled())
            self.assertTrue(d._opti_dll_combo.isEnabled())
            selector.setCurrentIndex(wine)

        with patch("nago_launcher.combos.find_system_wine", return_value={"label": "System Wine"}):
            self.assertEqual(self.edit(check)["optiscaler_dll"], "winmm.dll+proton")

    def test_warning_only_when_the_proton_build_cant_load_it(self):
        from nago_launcher.game_editor import graphics
        for support, warned in ((True, False), (None, False), (False, True)):
            with self.subTest(support=support):
                def check(d):
                    self.show_display(d)
                    with patch.object(graphics, "proton_supports_optiscaler", return_value=support):
                        d._opti_mode.button(d._OPTI_PROTON).click()
                        self.app.processEvents()
                        self.assertEqual(d._opti_warn_lbl.isVisible(), warned)
                        if warned:
                            self.assertIn("pick NAGO", d._opti_warn_lbl.text())
                        d._opti_mode.button(d._OPTI_OFF).click()
                self.edit(check)

    def test_warning_for_a_picked_build_without_support(self):
        # No mock on the check: a Valve-like build picked in the Proton tab,
        # whose selector gives the `proton` script's path, not the folder.
        import tempfile
        build = Path(tempfile.mkdtemp()) / "Proton 9.0 (Beta)"
        build.mkdir()
        (build / "proton").write_text("def main():\n    pass\n")

        def check(d):
            self.show_display(d)
            with patch.object(d.proton_selector, "selected_path",
                              return_value=str(build / "proton")):
                d._opti_mode.button(d._OPTI_PROTON).click()
                self.app.processEvents()
                self.assertTrue(d._opti_warn_lbl.isVisible())
                d._opti_mode.button(d._OPTI_OFF).click()
        self.edit(check)

    def test_configure_upscale_stages_model_and_crop_until_game_save(self):
        from nago_launcher.game_editor.upscale import UpscaleDialog

        def check(d):
            self.show_display(d)
            d._upscale_cb.setChecked(True)

            def configure(dialog):
                self.assertEqual(dialog.values(), ("fast", ""))
                dialog.model.setCurrentIndex(dialog.model.findData("8x32"))
                for i, field in enumerate(dialog.fields):
                    field.setText(str(i + 1))
                dialog.apply.click()
                return dialog.result()

            def reset(dialog):
                self.assertEqual(dialog.values(), ("8x32", "1,2,3,4"))
                dialog.reset.click()
                self.assertEqual(dialog.values(), ("fast", ""))
                dialog.cancel.click()
                return dialog.result()

            for action in (configure, reset):
                with patch.object(UpscaleDialog, "exec", action):
                    d._upscale_config_btn.click()
                self.assertEqual((d._upscale_model, d._upscale_crop), ("8x32", "1,2,3,4"))
                self.assertFalse(self.row()["upscale_crop"])

        row = self.edit(check)
        self.assertEqual((row["upscale_model"], row["upscale_crop"]), ("8x32", "1,2,3,4"))

        def reopen(d):
            self.assertEqual((d._upscale_model, d._upscale_crop), ("8x32", "1,2,3,4"))
            d._upscale_cb.setChecked(False)
        row = self.edit(reopen)
        self.assertEqual((row["upscale_model"], row["upscale_crop"]), ("8x32", "1,2,3,4"))

    def test_display_worst_case_needs_no_scrollbar(self):
        # The dialog's fixed height (EDIT_H) is sized for Display at its
        # tallest: two-line OptiScaler warning, rt-upscaler enabled, scan results.
        # Checked by the scrollbar itself: the content's minimumSizeHint
        # leaves out word-wrapped lines and once passed at 13 px too short.
        from PyQt6.QtWidgets import QScrollArea
        from nago_launcher import theme
        # NAGO's own stylesheet: its fonts and padding are what the user sees.
        # Unstyled, the page came out short enough to pass at 820.
        palette = self.app.palette()
        theme._apply_stylesheet(self.app, profile.load_config())
        self.addCleanup(self.app.setPalette, palette)
        self.addCleanup(theme.restyle_app, self.app, "")
        self.con.execute("UPDATE games SET optiscaler_dll='winmm.dll+proton'")
        self.con.commit()

        def check(d):
            d._target_screen = lambda: None     # no clamp to the test screen
            d._lock_height()
            d._v2_go("display")
            d.show()
            self.app.processEvents()
            # Simulate the scan completing after the dialog is already open.
            d._fsr_scan_token = object()
            d._on_fsr_scan_done(d._fsr_scan_token, [("FSR 2", "plain"), ("DLSS 2 (2.2.10)", "plain")])
            self.app.processEvents()
            footer = d._fsr_detect_lbl
            self.assertIn("Game support", footer.text())
            pane = d._v2_pages["display"]
            self.assertIsInstance(pane, QScrollArea)
            configure = d._upscale_config_btn
            controls = [d._hdr_cb, d._gamescope_cb, d._fsr4_cb, d._overlay_cb,
                        d._fps_limiter, d._fps_limit_combo, d._opti_mode,
                        d._opti_dll_combo, d._opti_patcher_cb, d._opti_ini_edit_btn,
                        d._opti_ini_reset_btn, d._upscale_cb, configure, footer]

            def positions():
                for _ in range(3):
                    self.app.processEvents()
                self.assertEqual(pane.verticalScrollBar().maximum(), 0)
                self.assertEqual(footer.parentWidget().geometry().bottom(), pane.widget().rect().bottom())
                for w in controls:
                    self.assertTrue(w.isVisible())
                return [(w.mapTo(d, w.rect().topLeft()), w.size()) for w in controls]

            original = positions()
            self.assertFalse(d._opti_warn_lbl.isVisible())
            self.assertTrue(d._opti_divider.isVisible())
            self.assertFalse(configure.isEnabled())
            d._upscale_cb.setChecked(True)
            self.assertEqual(positions(), original)
            self.assertTrue(configure.isEnabled())
            support.return_value = False
            d._refresh_opti_dll_states()
            self.assertEqual(positions(), original)
            warning = d._opti_warn_lbl
            self.assertTrue(warning.isVisible())
            self.assertGreater(warning.height(), 22)
            method = d._opti_dll_combo
            card = warning.parentWidget()
            self.assertEqual(card.objectName(), "displayCard")
            patcher = d._opti_patcher_cb
            self.assertTrue(card.isAncestorOf(patcher))
            self.assertTrue(card.isAncestorOf(method))
            self.assertFalse(d._opti_divider.isVisible())
            self.assertLess(patcher.mapTo(card, patcher.rect().bottomLeft()).y(), warning.y())
            self.assertLess(warning.geometry().bottom(),
                            method.mapTo(card, method.rect().topLeft()).y())
            self.assertLessEqual(warning.heightForWidth(warning.width()), warning.height())
            d._on_fsr_scan_done(d._fsr_scan_token, [
                ("FSR 3.1 · FSR 4 upgrade on DX12", "good"),
                ("DLSS 4 (310.1.2) + FG + RR", "plain"),
                ("XeSS 2.0.0 + FG", "plain"), ("OptiScaler installed", "warn")])
            self.assertEqual(positions(), original)
            self.assertLessEqual(footer.heightForWidth(footer.width()), footer.height())
            d._upscale_cb.setChecked(False)
            d._on_fsr_scan_done(d._fsr_scan_token, [])
            self.assertEqual(positions(), original)
        from nago_launcher.game_editor import graphics
        with patch.object(graphics, "proton_supports_optiscaler", return_value=True) as support:
            self.edit(check)

    def test_off_saves_nothing(self):
        self.con.execute("UPDATE games SET optiscaler_dll='winmm.dll+proton'")
        self.con.commit()

        def off(d):
            self.assertEqual(d._opti_mode.current(), d._OPTI_PROTON)
            d._opti_mode.button(d._OPTI_OFF).click()
        self.assertEqual(self.edit(off)["optiscaler_dll"], "")


class SettingsRowTests(cases_dialog.DesktopCase):
    def test_channel_row_needs_only_the_selectors_room_more(self):
        # With the status beside the buttons, OptiScaler's row needed 255 px
        # more than a plain row (572 vs 317 at 1x) and narrow windows drew
        # Install over the channel selector. Statuses sit under the names
        # now: the selector (and the gap before it) is the only difference.
        from nago_launcher import settings_page
        page = settings_page.SettingsPage(profile.load_config())
        page._v2_go("tools")
        page.show()
        self.app.processEvents()
        bar = page._opti_channel_bar
        opti = bar.parentWidget().minimumSizeHint().width()
        plain = page._lud_install_btn.parentWidget().minimumSizeHint().width()
        gap = bar.parentWidget().layout().spacing()
        self.assertLessEqual(opti - plain, bar.minimumWidth() + gap)   # fixed width


class ProtonSupportTests(ProfileCase):
    def build(self, name, script):
        d = self.root / name
        d.mkdir()
        if script is not None:
            (d / "proton").write_text(script)
        return str(d)

    def test_the_build_says_whether_it_reads_the_variable(self):
        ge = self.build("GE-Proton11-6", 'g.check_environment("PROTON_USE_OPTISCALER", "optiscaler")\n')
        valve = self.build("Proton 10.0", "def main():\n    pass\n")
        odd = self.build("empty", None)
        self.assertIs(optiscaler.proton_supports_optiscaler(ge), True)
        self.assertIs(optiscaler.proton_supports_optiscaler(valve), False)
        self.assertIsNone(optiscaler.proton_supports_optiscaler(odd))
        self.assertIsNone(optiscaler.proton_supports_optiscaler("GE-Proton"))
        self.assertIsNone(optiscaler.proton_supports_optiscaler(""))
        # The Proton picker hands over the script itself, not its folder.
        self.assertIs(optiscaler.proton_supports_optiscaler(valve + "/proton"), False)
        self.assertIs(optiscaler.proton_supports_optiscaler(ge + "/proton"), True)
        # A rename upstream: what NAGO sends is no longer read, so "no".
        with patch.object(optiscaler, "PROTON_OPTISCALER_ENV", "PROTON_OPTISCALER_V2"):
            optiscaler._PROTON_SUPPORT.clear()
            self.assertIs(optiscaler.proton_supports_optiscaler(ge), False)
        optiscaler._PROTON_SUPPORT.clear()
