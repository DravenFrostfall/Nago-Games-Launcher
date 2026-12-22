"""Release checks use disposable profiles and never contact upstream."""
from unittest.mock import Mock, patch

from PyQt6.QtCore import QObject, QPoint, pyqtSignal

from nago_launcher import settings_page, tools
from nago_launcher.settings import extensions, gog, runners, updates
from profile_case import DesktopCase


class Check(QObject):
    got_version = pyqtSignal(str)
    finished = pyqtSignal()

    def start(self):
        pass

    def complete(self, version):
        self.got_version.emit(version)
        self.finished.emit()


class UpdateTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.factory = self.replace(updates, "_worker", side_effect=lambda key: Check())
        self.replace(gog, "get_comet_version", return_value="v0.4.1")
        self.clock = self.replace(updates, "time")
        self.clock.time.return_value = 1000000000

    def page(self):
        page = settings_page.SettingsPage({})
        self.addCleanup(page.close)
        page.show()
        self.app.processEvents()
        return page

    def open_tools(self, page):
        page._v2_go("tools")
        self.app.processEvents()

    def test_only_visible_tools_checks_installed_tools_and_only_when_due(self):
        page = self.page()
        page._v2_go("wine")
        self.app.processEvents()
        self.factory.assert_not_called()
        self.open_tools(page)
        self.open_tools(page)
        self.factory.assert_called_once_with("comet")
        page._tool_checks["comet"].complete("v0.4.2")
        self.assertEqual(page._comet_install_btn.objectName(), "primary")
        page.hide()
        self.clock.time.return_value += updates.INTERVAL - 1
        reopened = self.page()
        self.open_tools(reopened)
        self.assertEqual(reopened._comet_install_btn.text(), "Update")
        self.factory.assert_called_once()
        self.clock.time.return_value += 1
        self.open_tools(reopened)
        self.assertEqual(self.factory.call_count, 2)
        reopened._tool_checks["comet"].complete("")
        self.assertEqual(reopened._comet_install_btn.text(), "Update")
        restarted = self.page()
        self.open_tools(restarted)
        self.assertEqual(self.factory.call_count, 2)
        self.assertEqual(restarted._comet_install_btn.text(), "Update")
        def recheck(menu, pos):
            action, = menu.actions()
            self.assertEqual(action.text(), "Check again")
            action.trigger()

        with patch.object(updates.QMenu, "exec", recheck):
            restarted._comet_install_btn.customContextMenuRequested.emit(QPoint())
        self.assertIn("comet", restarted._tool_checks)
        restarted._tool_checks["comet"].complete("0.4.1")
        self.assertEqual(restarted._comet_install_btn.text(), "Check")
        restarted._comet_install_btn.click()
        self.assertEqual(self.factory.call_count, 4)

    def test_ignore_downgrades_unknown_versions_and_changed_installations(self):
        self.assertEqual(updates._difference("umu", "umu-launcher 1.10.0", "v1.9.9"), "")
        self.assertIsNone(updates._difference("lud", "installed", "v1.2.3"))
        self.assertIsNone(updates._difference("asi", "v1.2.3", "unknown"))
        self.assertTrue(updates._difference("patcher", "2026-12-10-99ff", "2026-12-10-11aa"))
        page = self.page()
        self.open_tools(page)
        page._tool_checks["comet"].complete("v0.4.2")
        self.replace(gog, "get_comet_version", return_value="v0.4.2")
        restarted = self.page()
        self.open_tools(restarted)
        self.factory.assert_called_once()
        self.assertEqual(restarted._comet_install_btn.text(), "Check")

    def test_channels_can_finish_in_reverse_order(self):
        self.replace(extensions, "get_optiscaler_version", side_effect=lambda channel:
                     "v1.0" if channel == "stable" else "v2-pre1_20261210_abc")
        page = self.page()
        self.open_tools(page)
        page._opti_channel_bar.button(1).click()
        page._tool_checks["opti:nightly"].complete("v2-pre1_20261211_def")
        page._tool_checks["opti:stable"].complete("v1.0")
        self.assertEqual(page._opti_install_btn.text(), "Update")
        page._opti_channel_bar.button(0).click()
        self.assertEqual(page._opti_install_btn.text(), "Check")
        page._opti_channel_bar.button(1).click()
        self.assertEqual(page._opti_install_btn.text(), "Update")
        self.assertEqual(self.factory.call_count, 3)

    def test_all_cards_and_explicit_install(self):
        for name in ("umu", "winetricks", "ludusavi"):
            self.replace(runners, name + "_install_kind", return_value="managed")
            version = "20260125-next" if name == "winetricks" else "1.0"
            self.replace(runners, "get_" + name + "_version", return_value=version)
        self.replace(extensions, "get_asi_loader_version", return_value="v10.1.2")
        self.replace(extensions, "get_optipatcher_version", return_value="2026-12-10-abcdef12")
        self.replace(extensions, "get_optiscaler_version", return_value="v1.0")
        self.replace(extensions, "get_reshade_version", return_value="6.9.1")
        install = self.replace(settings_page.SettingsPage, "_install_winetricks")
        refresh = self.replace(settings_page.SettingsPage, "_refresh_ludusavi_db_quietly")
        page = self.page()
        self.open_tools(page)
        self.assertEqual(self.factory.call_count, 8)
        refresh.assert_not_called()
        self.assertEqual(page._wt_install_btn.text(), "Check")
        for key, result in {"asi": "v10.1.3", "patcher": "2026-12-14-123abcde",
                            "umu": "v1.1", "wt": "changed:20260125-next", "lud": "v1.0",
                            "opti:stable": "v1.0", "comet": "",
                            "reshade": "6.10.0"}.items():
            page._tool_checks[key].complete(result)
        for name in updates.NAMES:
            btn = getattr(page, f"_{name}_install_btn")
            self.assertEqual(btn.text(), "Update" if name in ("asi", "patcher", "umu", "wt", "reshade")
                             else "Check")
        install.assert_not_called()
        page._wt_install_btn.click()
        install.assert_called_once()
        with patch.object(runners, "ensure_tool_licenses"):
            page._on_winetricks_installed("20260125-next")
        self.assertEqual(page._wt_install_btn.text(), "Check")
        self.assertNotIn("latest", updates._read_checks()["wt"])
        page._lud_install_btn.click()
        refresh.assert_called_once()

    def test_winetricks_same_version_revision_is_read_only(self):
        script = self.root / "winetricks"
        original = b'WINETRICKS_VERSION="20260125-next"\n'
        script.write_bytes(original)
        self.replace(tools, "WINETRICKS_BIN", script)
        response = Mock(status_code=200, content=original)
        self.replace(tools, "_requests").return_value.get.return_value = response
        worker = tools.WinetricksLatestVersionWorker()
        results = []
        worker.got_version.connect(results.append)
        worker.run()
        response.content += b"# new build"
        worker.run()
        response.content = b"<html>not a script</html>"
        worker.run()
        response.status_code = 304
        worker.run()
        self.assertEqual(results, ["unchanged", "changed:20260125-next", "", "unchanged"])
        self.assertEqual(script.read_bytes(), original)
