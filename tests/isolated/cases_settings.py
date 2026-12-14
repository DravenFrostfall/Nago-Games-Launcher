"""Global settings, cancellation and writes from background jobs."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from unittest.mock import patch

from nago_launcher import combos, db, pages, prefix, settings_page
from profile_case import DesktopCase


class PersistenceTests(DesktopCase):
    def test_cancel_restores_manager_and_disabled_tray_choice(self):
        cfg = db.merge_save_config({"optiscaler_manager": "proton",
                                    "tray_on_game_run": False, "tray_show_on_exit": True})
        page = settings_page.SettingsPage(cfg)
        dialog = pages.SettingsDialog(page, None)
        page._opti_mgr_combo.setCurrentIndex(0)
        page._tray_on_game_run.setChecked(True)
        page._tray_show_on_exit.setChecked(False)
        dialog.reject()
        self.assertEqual(page._opti_mgr_combo.currentData(), "proton")
        self.assertFalse(page._tray_show_on_exit.isEnabled())
        self.assertTrue(page._tray_show_on_exit.isChecked())
        page._smooth_scroll_chk.setChecked(False)
        page._save()
        self.assertEqual(db.load_config()["optiscaler_manager"], "proton")
        self.assertTrue(db.load_config()["tray_show_on_exit"])

    def test_browse_does_not_restore_stale_snapshot(self):
        page = settings_page.SettingsPage(db.load_config())

        def choose(*args):
            db.merge_save_config({"umu_version": "new"})
            return str(self.root / "proton"), ""

        self.replace(combos.QFileDialog, "getOpenFileName", choose)
        page.proton_selector._browse()
        page._save()
        db._config_cache = None
        cfg = db.load_config()
        self.assertEqual(cfg["last_proton_browse_dir"], str(self.root))
        self.assertEqual(cfg["umu_version"], "new")

    def test_concurrent_merges_survive_reload(self):
        updates = {f"worker{i}": i for i in range(24)}
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda key: db.merge_save_config({key: updates[key]}), updates))
        disk = json.loads(db.CFG_PATH.read_text())
        self.assertEqual(db.load_config(), disk)
        self.assertEqual({key: disk[key] for key in updates}, updates)

    def test_prefix_validation_matches_launch_and_rejects_relative_paths(self):
        page = settings_page.SettingsPage(db.load_config())
        warning = self.replace(settings_page.NAGOMessageBox, "warning")
        page.prefix_path_input.setText("relative/path")
        page._save()
        warning.assert_called_once()
        self.assertFalse(page._last_save_ok)
        self.assertNotIn("prefixes_path", db.load_config())
        with patch.dict(os.environ, NAGO_TEST_DRIVE=str(self.root)):
            page.prefix_path_input.setText("$NAGO_TEST_DRIVE/prefixes")
            page._save()
            self.assertTrue(page._last_save_ok)
            self.assertEqual(prefix.get_prefixes_root(), self.root / "prefixes")
            self.assertTrue(prefix.get_prefixes_root().is_dir())

        self.assertEqual(prefix.get_prefixes_root(), self.root / "prefixes")

    def test_nested_config_edits_cannot_mutate_cache(self):
        cfg = db.merge_save_config({"window": {"width": 720}})
        cfg["window"]["width"] = 900
        db.load_config()["window"].clear()
        self.assertEqual(db.load_config()["window"], {"width": 720})

    def test_settings_in_fresh_interpreter(self):
        page = settings_page.SettingsPage(db.load_config())
        page._opti_mgr_combo.setCurrentIndex(1)
        page._scale_combo.setCurrentIndex(page._scale_combo.findData("144"))
        page._light_theme_chk.setChecked(True)
        page._add_env_row("NAGO_FLAG", "value=1")
        page._save()
        self.assertTrue(page._last_save_ok)
        code = """
import sys
from pathlib import Path
from PyQt6.QtWidgets import QApplication
from nago_launcher import db, settings_page, wine_reg, optiscaler
db.CFG_PATH = Path(sys.argv[1])
app = QApplication([])
page = settings_page.SettingsPage(db.load_config())
assert page._opti_mgr_combo.currentData() == optiscaler.optiscaler_manager() == 'proton'
assert page._scale_combo.currentData() == '144'
assert wine_reg._scale_dpi() == 144
assert page._light_theme_chk.isChecked()
assert page._collect_global_env() == 'NAGO_FLAG=value=1'
"""
        subprocess.run([sys.executable, "-c", code, str(db.CFG_PATH)], check=True, timeout=15)
