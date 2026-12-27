"""Global settings, cancellation and writes from background jobs."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from unittest.mock import patch

from nago_launcher import combos, config as profile, pages, prefix, settings_page
from nago_launcher.settings import extensions, gog
from profile_case import DesktopCase


class ChoiceTests(DesktopCase):
    def test_check_moves_without_resizing_segments(self):
        from nago_launcher.widgets import NAGOChoiceBar
        bar = NAGOChoiceBar(("Off", "NAGO", "Proton"), 1)
        bar.resize(320, 40)
        bar.show()
        self.addCleanup(bar.close)
        self.app.processEvents()
        buttons = [bar.button(i) for i in range(3)]
        geometry = [b.geometry() for b in buttons]
        events = []
        bar.changed.connect(events.append)
        before = bar.grab().toImage()
        buttons[2].click()
        buttons[2].click()
        self.app.processEvents()
        self.assertEqual(events, [2])
        self.assertEqual([b.isChecked() for b in buttons], [False, False, True])
        self.assertEqual(geometry, [b.geometry() for b in buttons])
        self.assertNotEqual(before, bar.grab().toImage())
        bar.setCurrent(1)
        self.assertEqual(events, [2])
        self.assertEqual(before, bar.grab().toImage())


class PersistenceTests(DesktopCase):
    def test_all_switches_use_the_same_keys_for_load_revert_and_save(self):
        page = settings_page.SettingsPage(profile.load_config())
        controls = {
            "show_play_button": page._show_play_btn_chk,
            "show_rating": page._show_rating_chk,
            "smooth_scroll": page._smooth_scroll_chk,
            "card_hover_details": page._hover_details_chk,
            "tray_on_game_run": page._tray_on_game_run,
            "tray_on_close": page._tray_on_close,
            "tray_show_on_exit": page._tray_show_on_exit,
            "tray_menu_icons": page._tray_menu_icons,
            "per_game_shader_cache": page._pg_shader_cache_chk,
            "protonfixes": page._protonfixes_chk,
        }
        for key, switch in controls.items():
            self.assertEqual(switch.isChecked(), profile.DEFAULTS[key])
            switch.setChecked(not profile.DEFAULTS[key])
        page._save()
        self.assertTrue(page._last_save_ok)
        saved = json.loads(profile.CFG_PATH.read_text())
        for key, switch in controls.items():
            self.assertEqual(saved[key], not profile.DEFAULTS[key])
            switch.setChecked(profile.DEFAULTS[key])
        page.revert()
        for key, switch in controls.items():
            self.assertEqual(switch.isChecked(), saved[key])

    def test_tray_menu_icons_change_on_save_without_restarting(self):
        from unittest.mock import Mock
        from PyQt6.QtWidgets import QMainWindow
        from nago_launcher import main_window

        class TrayWindow(main_window.MainWindow):
            def __init__(self):
                QMainWindow.__init__(self)
                self.config = profile.load_config()
                self.library_page = Mock(_cards={})
                self.tools_page = Mock(_cards={})
                self._set_status = Mock()
                self._tray_launch = Mock()
                self._setup_tray()

        win = TrayWindow()
        self.addCleanup(win.deleteLater)
        page = settings_page.SettingsPage(win.config)
        page.config_saved.connect(win._on_config_saved)
        menu = win._tray_menu
        menu.aboutToShow.emit()
        self.assertEqual(len(menu.actions()), 2)
        con = self.connect()
        con.execute("INSERT INTO games(name, exe_path, last_played) VALUES ('Demo', '/demo', 1)")
        con.commit()
        menu.aboutToShow.emit()
        self.assertTrue(page._tray_menu_icons.isChecked())
        icon = self.replace(win, "_tray_game_icon", wraps=win._tray_game_icon)
        page._tray_menu_icons.setChecked(False)
        page._save()
        for _ in range(2):
            actions = menu.actions()
            self.assertEqual([a.text() for a in actions], ["Demo", "", "Show NAGO", "Quit"])
            self.assertTrue(actions[1].isSeparator())
            self.assertTrue(all(a.icon().isNull() for a in actions))
            menu.aboutToShow.emit()
        icon.assert_not_called()
        menu.actions()[0].trigger()
        self.assertEqual(win._tray_launch.call_args.args[0]["name"], "Demo")
        page._tray_menu_icons.setChecked(True)
        page._save()
        icon.assert_called_once()
        entries = [a for a in menu.actions() if not a.isSeparator()]
        self.assertTrue(all(a.text().startswith(main_window._TRAY_GAP) for a in entries))
        self.assertTrue(all(not a.icon().isNull() for a in entries))

    def test_cancel_restores_channel_and_disabled_tray_choice(self):
        cfg = profile.merge_save_config({"optiscaler_channel": "nightly",
                                    "tray_on_game_run": False, "tray_show_on_exit": True})
        page = settings_page.SettingsPage(cfg)
        dialog = pages.SettingsDialog(page, None)
        page._opti_channel_bar.button(0).click()
        page._tray_on_game_run.setChecked(True)
        page._tray_show_on_exit.setChecked(False)
        dialog.reject()
        self.assertEqual(page._opti_channel_value(), "nightly")
        self.assertFalse(page._tray_show_on_exit.isEnabled())
        self.assertTrue(page._tray_show_on_exit.isChecked())
        page._smooth_scroll_chk.setChecked(False)
        page._save()
        self.assertEqual(profile.load_config()["optiscaler_channel"], "nightly")
        self.assertTrue(profile.load_config()["tray_show_on_exit"])

    def test_browse_does_not_restore_stale_snapshot(self):
        page = settings_page.SettingsPage(profile.load_config())

        def choose(*args):
            profile.merge_save_config({"umu_version": "new"})
            return str(self.root / "proton"), ""

        self.replace(combos.QFileDialog, "getOpenFileName", choose)
        page.proton_selector._browse()
        page._save()
        profile._config_cache = None
        cfg = profile.load_config()
        self.assertEqual(cfg["last_proton_browse_dir"], str(self.root))
        self.assertEqual(cfg["umu_version"], "new")

    def test_concurrent_merges_survive_reload(self):
        updates = {f"worker{i}": i for i in range(24)}
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda key: profile.merge_save_config({key: updates[key]}), updates))
        disk = json.loads(profile.CFG_PATH.read_text())
        self.assertEqual(profile.load_config(), disk)
        self.assertEqual({key: disk[key] for key in updates}, updates)

    def test_prefix_validation_matches_launch_and_rejects_relative_paths(self):
        page = settings_page.SettingsPage(profile.load_config())
        warning = self.replace(settings_page.NAGOMessageBox, "warning")
        page.prefix_path_input.setText("relative/path")
        page._save()
        warning.assert_called_once()
        self.assertFalse(page._last_save_ok)
        self.assertNotIn("prefixes_path", profile.load_config())
        with patch.dict(os.environ, NAGO_TEST_DRIVE=str(self.root)):
            page.prefix_path_input.setText("$NAGO_TEST_DRIVE/prefixes")
            page._save()
            self.assertTrue(page._last_save_ok)
            self.assertEqual(prefix.get_prefixes_root(), self.root / "prefixes")
            self.assertTrue(prefix.get_prefixes_root().is_dir())

        self.assertEqual(prefix.get_prefixes_root(), self.root / "prefixes")

    def test_nested_config_edits_cannot_mutate_cache(self):
        cfg = profile.merge_save_config({"window": {"width": 720}})
        cfg["window"]["width"] = 900
        profile.load_config()["window"].clear()
        self.assertEqual(profile.load_config()["window"], {"width": 720})

    def test_theme_preview_refreshes_live_icons_and_cancel_restores_them(self):
        from PyQt6.QtGui import QAction
        from PyQt6.QtWidgets import QPushButton
        from nago_launcher import icons, theme

        cfg = profile.merge_save_config({"theme": "light"})
        self.addCleanup(theme._apply_stylesheet, self.app, profile.DEFAULTS)
        theme._apply_stylesheet(self.app, cfg)
        page = settings_page.SettingsPage(cfg)
        # All three start with identical pixels, but have different dark colours.
        fixed = QPushButton()
        fixed.setIcon(icons.ph_icon("x", 22, "#52525b"))
        action = QAction(fixed)
        action.setIcon(icons.ph_icon("x", 22, ("#7e7e88", "#52525b")))
        fixed.addAction(action)
        label = icons.ph_label("x", 22)
        row = combos._PPRow("Browse", icon="folder-simple")
        spinner = icons._ButtonSpinner(page._env_add_btn)
        spinner.start()
        self.addCleanup(spinner.stop)
        white = page.v2_save_btn.icon().pixmap(22, 22).toImage()

        def check(default, muted):
            expected = icons.ph_icon("x", 22, default).pixmap(22, 22).toImage()
            self.assertEqual(page.v2_cancel_btn.icon().pixmap(22, 22).toImage(), expected)
            self.assertEqual(label.pixmap().toImage(), expected)
            row.grab()
            self.assertEqual(row._icon_pm.toImage(),
                             icons.ph_icon("folder-simple", 16, default).pixmap(16, 16).toImage())
            self.assertEqual(action.icon().pixmap(22, 22).toImage(),
                             icons.ph_icon("x", 22, muted).pixmap(22, 22).toImage())
            self.assertEqual(fixed.icon().pixmap(22, 22).toImage(),
                             icons.ph_icon("x", 22, "#52525b").pixmap(22, 22).toImage())
            self.assertEqual(page.v2_save_btn.icon().pixmap(22, 22).toImage(), white)

        check("#52525b", "#52525b")
        page._theme_dark.click()
        page._preview_appearance()
        check("#c8c8d0", theme._tint("#7e7e88"))
        spinner.stop()
        self.assertEqual(page._env_add_btn.icon().cacheKey(), icons.ph_icon("plus", 22).cacheKey())
        page._theme_midnight.click()
        page._preview_appearance()
        check("#c8c8d0", "#9ba2ab")
        page.revert()
        check("#52525b", "#52525b")

    def test_midnight_preview_cancel_save_and_reopen(self):
        from PyQt6.QtTest import QTest
        from nago_launcher import theme

        cfg = profile.merge_save_config({"theme": "dark", "accent_color": "#2563eb"})
        self.addCleanup(theme._apply_stylesheet, self.app, profile.DEFAULTS)
        theme._apply_stylesheet(self.app, cfg)
        original = self.app.styleSheet()
        page = settings_page.SettingsPage(cfg)
        dialog = pages.SettingsDialog(page)
        dialog.show()
        self.app.processEvents()
        page._theme_midnight.click()
        page._pick_accent("#16a34a")
        QTest.qWait(150)
        self.assertGreaterEqual(page._theme_midnight.width(), page._theme_midnight.sizeHint().width())
        self.assertEqual(self.app.palette().window().color().name(), "#121419")
        self.assertEqual(self.app.palette().highlight().color().name(), "#16a34a")
        self.assertEqual(self.app.palette().link().color().name(), "#4ade80")
        self.assertEqual(theme._t(theme.DARK_CARD_BG, "#ffffff"), "#22262d")
        self.assertEqual(theme.DARK_TOKENS["__T_SURFACE2__"], "#0f1115")
        self.assertEqual(theme.DARK_TOKENS["__T_SIDEBAR_BG__"], "#1c1f25")
        self.assertEqual(theme.DARK_TOKENS["__T_BORDER3__"], "#3c4450")
        self.assertEqual(theme.DARK_TOKENS["__T_SEPARATOR__"], "#343b45")
        self.assertNotIn("__T_", self.app.styleSheet())
        self.assertEqual(profile.load_config()["theme"], "dark")
        page.v2_cancel_btn.click()
        self.assertEqual(self.app.styleSheet(), original)
        self.assertTrue(page._theme_dark.isChecked())
        self.assertFalse(page._preview_timer.isActive())

        reopened = pages.SettingsDialog(page)
        page._theme_midnight.click()
        page.v2_save_btn.click()
        self.assertTrue(reopened.result())
        saved = profile.load_config()
        self.assertEqual(saved["theme"], "midnight")
        self.assertEqual(saved["accent_color"], "#2563eb")
        self.assertTrue(settings_page.SettingsPage(saved)._theme_midnight.isChecked())

    def test_midnight_roundtrip_and_quick_return_to_saved_theme(self):
        from nago_launcher import theme

        cfg = profile.merge_save_config({"theme": "midnight", "accent_color": "#2563eb"})
        self.addCleanup(theme._apply_stylesheet, self.app, profile.DEFAULTS)
        theme._apply_stylesheet(self.app, cfg)
        original = self.app.styleSheet()
        page = settings_page.SettingsPage(cfg)
        for button in (page._theme_light, page._theme_dark):
            button.click()
            page._preview_appearance()
            self.assertNotEqual(self.app.styleSheet(), original)
            page._theme_midnight.click()
            page._save()
            self.assertTrue(page._last_save_ok)
            self.assertEqual(self.app.styleSheet(), original)
            self.assertFalse(page._preview_timer.isActive())

    def test_paper_covers_every_light_colour_and_restores_light(self):
        import re
        from nago_launcher import theme

        greys = [v for v in theme._STOCK_LIGHT_TOKENS.values()
                 if re.fullmatch("#[0-9a-f]{6}", v) and theme._paper_tint(v) != v]
        warm = [theme._paper_tint(v) for v in greys]
        self.assertGreater(len(greys), 40)
        for colour in warm:
            # Warm, and unchanged by a second pass through the ramp.
            self.assertLess(int(colour[5:], 16), int(colour[1:3], 16), colour)
            self.assertEqual(theme._paper_tint(colour), colour)
        self.assertEqual(theme._paper_tint("#dc2626"), "#dc2626")

        cfg = profile.merge_save_config({"theme": "light", "accent_color": "#eab308"})
        self.addCleanup(theme._apply_stylesheet, self.app, profile.DEFAULTS)
        theme._apply_stylesheet(self.app, cfg)
        original = self.app.styleSheet()
        window = self.app.palette().window().color().name()
        page = settings_page.SettingsPage(cfg)
        dialog = pages.SettingsDialog(page)
        dialog.show()
        self.app.processEvents()
        for button in page._theme_bar._btns:
            self.assertGreaterEqual(button.width(), button.sizeHint().width(), button.text())

        page._theme_paper.click()
        page._preview_appearance()
        # Custom widgets take their light branch, with the warm colours.
        self.assertEqual(theme._current_theme(), "light")
        self.assertEqual(self.app.palette().window().color().name(), theme._paper_tint("#f0f0f3"))
        self.assertEqual(theme._t("#18181b", "#ffffff"), "#fffcf5")
        self.assertNotIn("__T_", self.app.styleSheet())
        for grey in ("#f0f0f3", "#dcdce2", "#ececf1"):
            self.assertNotIn(grey, self.app.styleSheet())
        page.v2_cancel_btn.click()
        self.assertEqual(self.app.styleSheet(), original)
        self.assertEqual(self.app.palette().window().color().name(), window)
        self.assertEqual(theme._t("#18181b", "#ffffff"), "#ffffff")

        page._theme_paper.click()
        page._save()
        self.assertEqual(profile.load_config()["theme"], "paper")
        self.assertTrue(settings_page.SettingsPage(profile.load_config())._theme_paper.isChecked())

    def test_paper_text_stays_readable_with_every_accent(self):
        from nago_launcher import theme

        tokens = theme._PAPER_TOKENS
        surfaces = [tokens[f"__T_{k}__"] for k in ("BG", "SIDEBAR_BG", "SECTION_BG", "CARD_BG", "TOPBAR_BG")]
        texts = [tokens[f"__T_TEXT{n}__"] for n in ("", *range(2, 9))]
        texts += [theme._darken_until_readable(accent, tokens["__T_SIDEBAR_BG__"]) for accent in theme.ACCENT_COLORS]
        for text in texts:
            for surface in surfaces:
                self.assertGreaterEqual(theme._contrast(text, surface), 4.5, (text, surface))

    def test_dim_text_stays_readable_in_every_theme(self):
        from nago_launcher import theme

        palettes = {"dark": theme._STOCK_TOKENS, "midnight": theme._MIDNIGHT_TOKENS,
                    "light": theme._STOCK_LIGHT_TOKENS, "paper": theme._PAPER_TOKENS}
        # Greyed-out text only has to be readable; the rest is live text.
        # Floors, not targets: it used to be 1.5:1, which was unreadable.
        checks = (
            (2.4, ("TEXT_DISABLED",), ("SIDEBAR_BG", "SECTION_BG", "CARD_BG", "DISABLED_BG", "SURFACE")),
            (2.4, ("PLACEHOLDER",), ("INPUT_DIS_BG",)),
            (3.4, ("PLACEHOLDER", "PLACEHOLDER_HI"), ("SURFACE2",)),
            (3.4, ("TEXT4", "TEXT5", "TEXT6", "TEXT8", "EMPTY"),
             ("BG", "SIDEBAR_BG", "SECTION_BG", "TOPBAR_BG", "DIALOG_BG")),
        )
        for name in ("light", "paper"):
            self.assertEqual(palettes[name]["__T_PRIMARY_OFF_BG__"], palettes[name]["__T_DISABLED_BG__"])
        for name in ("light", "paper"):     # Edit Game's cards show, and so do their fields
            tokens = palettes[name]
            panel = tokens["__T_PANEL_BG__"]
            for other in ("DIALOG_BG", "SURFACE2", "BTN_BG"):
                self.assertGreaterEqual(theme._contrast(tokens[f"__T_{other}__"], panel), 1.15, (name, other))
            for text in ("#bf2222", "#406f00", "#0068b5", "#92400e", "#0369a1"):
                self.assertGreaterEqual(theme._contrast(text, panel), 4.5, (name, text))
        for name, tokens in palettes.items():
            for floor, texts, surfaces in checks:
                for text in texts:
                    for surface in surfaces:
                        a, b = tokens[f"__T_{text}__"], tokens[f"__T_{surface}__"]
                        self.assertGreaterEqual(theme._contrast(a, b), floor, (name, text, surface))

    def test_save_is_dark_on_yellow_and_sky_and_white_on_other_accents(self):
        from nago_launcher import theme

        dark = [a for a in theme.ACCENT_COLORS if theme._on_accent(a) != "#ffffff"]
        self.assertEqual(dark, ["#eab308", "#0ea5e9"])
        # Hover and pressed too.
        for accent in dark:
            for fill in (accent, theme._lighten_hex(accent, 35), theme._darken_hex(accent, 20)):
                self.assertGreaterEqual(theme._contrast(theme._on_accent(accent), fill), 4.5)

        cfg = profile.merge_save_config({"theme": "dark", "accent_color": "#4f46e5"})
        self.addCleanup(theme._apply_stylesheet, self.app, profile.DEFAULTS)
        theme._apply_stylesheet(self.app, cfg)
        page = settings_page.SettingsPage(cfg)

        def ink():
            image = page.v2_save_btn.icon().pixmap(22, 22).toImage()
            return max((image.pixelColor(x, y) for x in range(image.width())
                        for y in range(image.height())), key=lambda c: c.alpha()).name()

        self.assertEqual(ink(), "#ffffff")
        page._pick_accent("#eab308")
        page._preview_appearance()
        self.assertEqual(ink(), "#18181b")
        self.assertIn("color: #18181b", self.app.styleSheet())
        page.revert()
        self.assertEqual(ink(), "#ffffff")

    def test_switch_description_keeps_its_descenders(self):
        from nago_launcher.widgets_base import NAGOCheckBox

        for size in (13, 14):
            box = NAGOCheckBox("Label")
            box._desc_px = size
            box.sw_centred = False
            box.setSwitch("gypqj gypqj")
            exact, roomy = box.sizeHint(), box.sizeHint()
            roomy.setHeight(exact.height() + 10)
            images = []
            for hint in (exact, roomy):
                box.setFixedSize(hint)
                images.append(box.grab().toImage())
            short, tall = images
            for y in range(tall.height()):
                for x in range(tall.width()):
                    want = tall.pixel(x, y)
                    got = short.pixel(x, y) if y < short.height() else tall.pixel(0, y)
                    if want != got:
                        self.fail(f"{size}px description is cut at row {y}")

    def test_settings_in_fresh_interpreter(self):
        page = settings_page.SettingsPage(profile.load_config())
        page._opti_channel_bar.button(1).click()
        page._scale_combo.setCurrentIndex(page._scale_combo.findData("144"))
        page._theme_light.click()
        page._add_env_row("NAGO_FLAG", "value=1")
        # A channel preference must never trigger installation.
        with patch.object(page, "_install_opti") as install:
            page._save()
        install.assert_not_called()
        self.assertTrue(page._last_save_ok)
        code = """
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from nago_launcher import config as profile, settings_page, wine_reg, optiscaler
profile.CFG_PATH = Path(sys.argv[1])
app = QApplication([])
page = settings_page.SettingsPage(profile.load_config())
assert page._opti_channel_value() == optiscaler.optiscaler_channel() == 'nightly'
assert page._scale_combo.currentData() == '144'
assert wine_reg._scale_dpi() == 144
assert page._theme_light.isChecked()
assert page._collect_global_env() == 'NAGO_FLAG=value=1'
"""
        subprocess.run([sys.executable, "-c", code, str(profile.CFG_PATH)], check=True, timeout=15)

    def test_visible_controls_survive_cancel_and_reopen(self):
        cfg = profile.merge_save_config({"steam_api_key": "old", "theme": "dark"})
        page = settings_page.SettingsPage(cfg)
        self.assertFalse(hasattr(page, "_panel"))
        saves = []
        page.config_saved.connect(saves.append)
        dialog = pages.SettingsDialog(page)
        page._theme_light.click()
        page._theme_light.click()
        self.assertTrue(page._theme_light.isChecked())
        self.assertFalse(page._theme_dark.isChecked())
        nw = self.root / "nw"
        nw.touch()
        self.replace(extensions.QFileDialog, "getOpenFileName", return_value=(str(nw), ""))
        page._v2_go("tools")
        page._nw_browse_btn.click()
        self.assertEqual(page._nwjs_hint.text(), "Ready")
        page.v2_cancel_btn.click()
        self.assertTrue(page._theme_dark.isChecked())
        self.assertEqual(page._nwjs_hint.text(), "Not set")
        self.assertFalse(saves)
        reopened = pages.SettingsDialog(page)
        page._theme_light.click()
        page._nw_browse_btn.click()
        profile.merge_save_config({"steam_api_key": "new"})
        page.v2_save_btn.click()
        self.assertEqual(len(saves), 1)
        self.assertEqual(saves[0]["steam_api_key"], "new")
        self.assertEqual(saves[0]["theme"], "light")
        self.assertEqual(saves[0]["nwjs_path"], str(nw))

    def test_tools_grid_keeps_actions_in_place(self):
        from PyQt6.QtWidgets import QFrame, QLabel
        from nago_launcher import theme, tooltips

        self.addCleanup(self.app.setPalette, self.app.palette())
        self.addCleanup(theme.restyle_app, self.app, self.app.styleSheet())
        cfg = profile.load_config()
        theme._apply_stylesheet(self.app, cfg)
        page = settings_page.SettingsPage(cfg)
        page._v2_go("tools")
        dialog = pages.SettingsDialog(page)
        self.addCleanup(dialog.hide)
        dialog.show()
        pane = page._v2_pages["tools"]
        for _ in range(4):
            self.app.processEvents()
        tiles = pane.findChildren(QFrame, "toolTile")
        self.assertEqual(len(tiles), 9)
        labels = {w.text() for w in pane.findChildren(QLabel)}
        self.assertIn("GOG comet", labels)
        self.assertFalse(labels.intersection({"GRAPHICS", "GOG"}))
        left = page._umu_install_btn.parentWidget()
        right = page._wt_install_btn.parentWidget()
        self.assertLess(left.geometry().right(), right.x())
        self.assertEqual(left.y(), right.y())
        for wide in (page._opti_install_btn.parentWidget(), page._reshade_install_btn.parentWidget(),
                     page._comet_install_btn.parentWidget()):
            self.assertEqual(wide.x(), left.x())
            self.assertEqual(wide.geometry().right(), right.geometry().right())
        button = page._umu_install_btn
        before = button.mapTo(pane, button.rect().topLeft())
        status = "Downloading a new version of umu-launcher, 42% complete"
        page._umu_ver_pill.setText(status)
        for tip, role in [(tooltips.INSTALL_UPDATE, "primary"), (tooltips.CHECK_UPDATES, "secondary")]:
            button.setToolTip(tip)
            self.app.processEvents()
            self.assertEqual(button.objectName(), role)
            self.assertEqual(button.mapTo(pane, button.rect().topLeft()), before)
            self.assertLess(page._umu_ver_pill.geometry().right(), button.x())
            self.assertEqual(page._umu_ver_pill.toolTip(), status)
        self.assertLess(page._opti_channel_bar.geometry().right(), page._opti_install_btn.x())

    def test_gog_link_opens_browser_and_arms_clipboard_only_when_installed(self):
        from PyQt6.QtCore import Qt, QUrl
        from PyQt6.QtTest import QTest

        self.replace(gog, "get_comet_version", return_value="")
        self.replace(gog, "gog_is_logged_in", return_value=False)
        browser = self.replace(gog.QDesktopServices, "openUrl", return_value=True)
        page = settings_page.SettingsPage(profile.load_config())
        self.addCleanup(page.close)
        page._v2_go("tools")
        page.resize(580, 700)
        page.show()
        self.app.processEvents()
        link, field = page._gog_login_link, page._gog_code_input
        action = page._comet_install_btn
        self.assertFalse(link.isVisible())
        self.assertFalse(field.isVisible())
        self.replace(gog, "get_comet_version", return_value="1.0")
        page._refresh_comet_status()
        self.app.processEvents()
        self.assertTrue(link.isVisible())
        self.assertFalse(field.isVisible())
        self.assertIs(link.parentWidget(), action.parentWidget())
        self.assertLess(page._comet_ver_pill.geometry().right(), link.x())
        self.assertLess(link.geometry().right(), action.x())
        self.assertLessEqual(abs(link.geometry().center().y() - action.geometry().center().y()), 1)
        QTest.mouseClick(link, Qt.MouseButton.LeftButton)
        browser.assert_called_once_with(QUrl(gog.GOG_LOGIN_URL))
        self.assertTrue(page._gog_clip_armed)
        self.app.processEvents()
        # The paste box takes the link's place, on the same line.
        self.assertFalse(link.isVisible())
        self.assertTrue(field.isVisible())
        self.assertLess(field.geometry().right(), page._gog_submit_btn.x())
        self.assertLess(page._gog_submit_btn.geometry().right(), action.x())
        self.assertIn("2 minutes", page._gog_note._full)
        page._v2_go("gen")
        self.assertFalse(page._gog_clip_armed)
        page._v2_go("tools")
        self.assertTrue(link.isVisible())
        self.assertTrue(page._gog_note.isHidden())

    def test_tools_status_and_gog_signin_visibility(self):
        self.replace(gog, "get_comet_version", return_value="1.0")
        login = self.replace(gog, "gog_is_logged_in", return_value=True)
        page = settings_page.SettingsPage(profile.load_config())
        page._v2_go("tools")
        page.resize(580, 700)
        page.show()
        self.addCleanup(page.close)
        self.app.processEvents()
        action = page._comet_install_btn
        position = action.mapTo(page, action.rect().topLeft())
        self.assertTrue(page._gog_code_input.isHidden())
        self.assertTrue(page._gog_login_link.isHidden())
        self.assertFalse(page._gog_logout_btn.isHidden())
        self.assertTrue(page.comet_username_input.isEnabled())
        self.assertEqual(page._comet_install_btn.text().strip(), "Check")
        login.return_value = False
        page._refresh_gog_login_state()
        self.app.processEvents()
        self.assertTrue(page._gog_login_link.isVisible())
        self.assertEqual(action.mapTo(page, action.rect().topLeft()), position)
        self.assertTrue(page._gog_code_input.isHidden())
        self.assertTrue(page.comet_username_input.isHidden())
        self.assertTrue(page._gog_logout_btn.isHidden())
        self.assertTrue(page._gog_note.isHidden())
        page._gog_status("Full message")
        self.assertTrue(page._gog_note.isVisible())
        self.assertEqual(page._gog_note.text(), "Full message")
        page._refresh_gog_login_state()
        self.assertTrue(page._gog_note.isHidden())

    def test_tool_status_lines_fit_their_rows(self):
        # Versions as long as the real ones, and every progress message.
        from nago_launcher import pages, theme
        from nago_launcher.settings import updates
        theme._apply_stylesheet(self.app, profile.load_config())
        self.addCleanup(self.app.setStyleSheet, "")
        self.replace(gog, "get_comet_version", return_value="v0.13.1")
        self.replace(gog, "gog_is_logged_in", return_value=True)    # its fullest row
        page = settings_page.SettingsPage(profile.load_config())
        self.replace(page, "_tools_opened")
        window = pages.SettingsDialog(page, None)
        self.addCleanup(window.close)
        window.show()
        page._v2_go("tools")
        page._opti_channel_bar.button(1).click()
        builds = {"umu": ("1.12.0", "1.12.1"), "lud": ("0.30.10", "v0.31.10"),
                  "comet": ("v0.13.1", "v0.14.2"), "reshade": ("6.9.1", "6.10.0"),
                  "wt": ("20260125-next", "20261212-next"), "asi": ("v10.1.2", "v10.1.13"),
                  "patcher": ("2026-12-10-abcdef12", "2026-12-14-123abcde"),
                  "opti": ("v10.0.0-pre1_20261219_ce7aba6e", "v10.0.0-pre12_20261221_aa7aba6e")}
        self.assertEqual(set(builds), set(updates.NAMES))
        page._checks = {}
        for name, (current, latest) in builds.items():
            pill = getattr(page, f"_{name}_ver_pill")
            for new in (latest, current):
                page._checks[page._tool_key(name)] = dict(current=current, latest=new, attempt=1)
                page._show_tool(name, current, True)
                self.app.processEvents()
                self.assertEqual(pill.text(), pill._full, name)
                if name in ("opti", "wt") and new == latest:
                    self.assertIn("Installed: ", pill.toolTip())
            for text in ("Checking…", "Up to date", "Downloading 100%", "Verifying…", "Unpacking…",
                         "Extracting…", "Check failed", "Not installed"):
                pill.setText(text)
                self.app.processEvents()
                self.assertEqual(pill.text(), text, name)

    def test_settings_window_keeps_its_height_at_every_gog_step(self):
        # The owner's rule: no window grows without their say-so (AGENTS.md).
        from PyQt6.QtWidgets import QScrollArea
        from nago_launcher import pages, theme
        if self.app.primaryScreen().availableGeometry().height() < 800:
            self.skipTest("the window is capped to this small screen")
        theme._apply_stylesheet(self.app, profile.load_config())
        self.addCleanup(self.app.setStyleSheet, "")
        self.replace(gog.QDesktopServices, "openUrl", return_value=True)
        version = self.replace(gog, "get_comet_version", return_value="1.0")
        login = self.replace(gog, "gog_is_logged_in", return_value=False)
        steps = {
            "not installed": lambda p: None,
            "signed out": lambda p: None,
            "pasting": lambda p: p._on_gog_open_login(),
            "failed": lambda p: p._on_gog_login_failed("A very long\nerror message. " * 20),
            "signed in, no name": lambda p: p._on_gog_login_ok(),
        }
        for step, go in steps.items():
            with self.subTest(step=step):
                version.return_value = "" if step == "not installed" else "1.0"
                login.return_value = step.startswith("signed in")
                page = settings_page.SettingsPage(profile.load_config())
                self.replace(page, "_tools_opened")
                window = pages.SettingsDialog(page, None)
                self.addCleanup(window.close)
                window.show()
                page._v2_go("tools")
                go(page)
                for _ in range(4):
                    self.app.processEvents()
                self.assertEqual(window.height(), 749)
                self.assertFalse([a for a in window.findChildren(QScrollArea)
                                  if a.isVisible() and a.verticalScrollBar().maximum()])
                shown = [w for w in (page._gog_login_link, page._gog_code_input, page._gog_submit_btn,
                                     page.comet_username_input, page._gog_logout_btn,
                                     page._comet_install_btn) if w.isVisible()]
                for left, right in zip(shown, shown[1:]):
                    self.assertLess(left.geometry().right(), right.x())

    def test_tab_navigation_disarms_gog_and_revert_rebuilds_env_once(self):
        page = settings_page.SettingsPage(dict(profile.load_config(), global_env="X=a=b\nY=2"))
        self.addCleanup(page._disarm_gog_clipboard)
        page._v2_nav["tools"].click()
        self.assertEqual(page._v2_cur, "tools")
        page._arm_gog_clipboard()
        self.assertTrue(page._gog_clip_armed)
        page._v2_nav["wine"].click()
        self.assertFalse(page._gog_clip_armed)
        self.assertFalse(page._gog_clip_timer.isActive())
        for key in ("gen", "wine", "tools"):
            page._v2_nav[key].click()
            self.assertIs(page._v2_stack.currentWidget(), page._v2_pages[key])
            page._add_env_row("UNSAVED", "1")
            page.revert()
            self.assertEqual(page._collect_global_env(), "X=a=b\nY=2")

    def test_manifest_refresh_is_single_flight_and_marks_success_only(self):
        from nago_launcher.settings import runners

        page = settings_page.SettingsPage(profile.load_config())
        factory = self.replace(runners, "LudusaviManifestUpdateWorker")
        mark = self.replace(runners, "manifest_checked_now")
        page._refresh_ludusavi_db_quietly()
        page._refresh_ludusavi_db_quietly()
        factory.assert_called_once()
        worker = factory.return_value
        worker.start.assert_called_once()
        worker.failed.connect.call_args.args[0]("offline")
        worker.finished.connect.call_args_list[0].args[0]()
        mark.assert_not_called()
        page._refresh_ludusavi_db_quietly()
        self.assertEqual(factory.call_count, 2)
        worker.finished_ok.connect.call_args.args[0]("updated")
        mark.assert_called_once()
