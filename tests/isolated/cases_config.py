"""Profile defaults, isolation, partial writes and background bookkeeping."""

from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from nago_launcher import config, tools
from profile_case import ProfileCase


class ConfigTests(ProfileCase):
    def test_partial_profile_keeps_unknown_keys_and_does_not_materialize_defaults(self):
        old = {"show_rating": False, "extension": {"values": [1, 2]}}
        config.CFG_PATH.write_text(json.dumps(old))
        self.assertTrue(config.get_setting("show_play_button"))
        self.assertFalse(config.get_setting("show_rating"))
        self.assertEqual(config.get_setting("prefix_scale"), "auto")
        config.merge_save_config({"last_view": "tools"})
        self.assertEqual(json.loads(config.CFG_PATH.read_text()), dict(old, last_view="tools"))

    def test_snapshot_and_latest_value_are_independent(self):
        first = config.merge_save_config({"global_env": "A=1", "window": {"x": 20}})
        config.merge_save_config({"global_env": "A=2"})
        self.assertEqual(config.get_setting("global_env", first), "A=1")
        self.assertEqual(config.get_setting("global_env", {}), "")
        self.assertEqual(config.get_setting("global_env"), "A=2")
        config.read_config("window").clear()
        self.assertEqual(config.read_config("window"), {"x": 20})

    def test_malformed_dimensions_use_safe_values_without_editing_profile(self):
        for value, expected in [(None, 180), ("bad", 180), ("200", 200), (0, 140), (400, 280)]:
            with self.subTest(value=value):
                snapshot = {"card_width": value}
                self.assertEqual(config.get_setting("card_width", snapshot), expected)
                self.assertEqual(snapshot["card_width"], value)
        self.assertEqual(config.get_setting("logs_drawer_h", {"logs_drawer_h": "bad"}), 300)

    def test_browse_history_is_current_and_separate_for_each_picker(self):
        first = config.load_config()
        second = config.load_config()
        config.remember_browse_dir(first, "/games/demo.exe")
        self.assertEqual(config.browse_dir(key="last_cover_dir"), "/games")
        self.assertEqual(config.browse_dir("/fallback", key="last_proton_browse_dir"), "/fallback")
        config.remember_browse_dir(None, "/art/demo.png", key="last_cover_dir")
        config.remember_browse_dir(second, "/runner/proton", key="last_proton_browse_dir")
        self.assertEqual(config.browse_dir(), "/games")
        self.assertEqual(config.browse_dir(key="last_cover_dir"), "/art")
        self.assertEqual(config.browse_dir(key="last_proton_browse_dir"), "/runner")

    def test_failed_browse_write_preserves_live_snapshot_and_profile(self):
        live = config.merge_save_config({"last_browse_dir": "/old"})
        before = config.CFG_PATH.read_bytes()
        with patch.object(config.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                config.remember_browse_dir(live, "/new/game.exe")
        self.assertEqual(live["last_browse_dir"], "/old")
        self.assertEqual(config.browse_dir(), "/old")
        self.assertEqual(config.CFG_PATH.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [config.CFG_PATH])

    def test_invalid_profile_is_never_replaced_by_a_partial_write(self):
        for text in ("[]", "null", '{"theme":'):
            with self.subTest(text=text):
                config.CFG_PATH.write_text(text)
                with self.assertRaises(ValueError):
                    config.merge_save_config({"last_view": "library"})
                self.assertEqual(config.CFG_PATH.read_text(), text)

    def test_concurrent_runner_stamps_preserve_other_entries(self):
        config.merge_save_config({"umu_checked": {"runtime": 5}, "theme": "light"})
        keys = [f"runner-{i}" for i in range(24)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(tools._umu_mark, [[key] for key in keys]))
        saved = json.loads(config.CFG_PATH.read_text())
        self.assertEqual(saved["theme"], "light")
        self.assertEqual(saved["umu_checked"]["runtime"], 5)
        self.assertEqual(set(saved["umu_checked"]), {"runtime", *keys})
        self.assertEqual(config.read_config("umu_checked"), saved["umu_checked"])
