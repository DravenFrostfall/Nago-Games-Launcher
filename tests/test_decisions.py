"""Application decisions run without a Qt application, SQLite or installed runners."""

from itertools import product
import unittest
from unittest.mock import Mock

from nago_launcher import game_settings, library_model, steam_options


class DisplayTests(unittest.TestCase):
    def test_temporary_constraints_leave_saved_choices_intact(self):
        for kind, hdr, gs, upscale, wayland in product(("proton", "gog"), *[(False, True)] * 4):
            with self.subTest(kind=kind, hdr=hdr, gs=gs, upscale=upscale, wayland=wayland):
                prefs = game_settings.DisplayPreferences(wayland, hdr, gs, upscale,
                                                         game_settings.FpsLimiter.MANGOHUD, True)
                state = prefs.resolve(kind, gamescope_installed=True, upscale_installed=True,
                                      system_wine=False)
                self.assertEqual(state.hdr, hdr and not upscale)
                self.assertEqual(state.gamescope, gs and not upscale)
                self.assertEqual(state.wayland, not upscale and (wayland or (hdr and not gs)))
                self.assertEqual(state.wayland_enabled, not upscale and (gs or not hdr))
                self.assertEqual(prefs.saved_fields(kind), {
                    "use_wayland": int(wayland), "hdr_enabled": int(hdr),
                    "gamescope_enabled": int(gs), "upscale_enabled": int(upscale),
                    "fps_limiter": 1, "fps_overlay": 1,
                    "mangohud_enabled": 1, "proton_fps": 0,
                })

    def test_steam_keeps_monitor_hdr_separate_from_wrappers(self):
        prefs = game_settings.DisplayPreferences(False, True, True, True,
                                                 game_settings.FpsLimiter.PROTON, True)
        self.assertEqual(prefs.saved_fields("steam"), {
            "use_wayland": 0, "hdr_enabled": 1, "gamescope_enabled": 0,
            "upscale_enabled": 0, "fps_limiter": 1, "fps_overlay": 0,
            "mangohud_enabled": 0, "proton_fps": 0,
        })

    def test_missing_tools_do_not_block_hdr(self):
        prefs = game_settings.DisplayPreferences(False, True, True, True,
                                                 game_settings.FpsLimiter.MANGOHUD, False)
        state = prefs.resolve("proton", gamescope_installed=False, upscale_installed=False,
                              system_wine=False)
        self.assertTrue(state.hdr)
        self.assertTrue(state.requires_wayland)
        self.assertFalse(state.gamescope_enabled)


class FpsSplitTests(unittest.TestCase):
    """Old single Overlay control (Off / MangoHud / Proton) -> Frame limiter + Overlay."""

    HUD = "DXVK_HUD=fps,frametimes,scale=1.2,opacity=0.8"

    def legacy(self, installed=True, global_env=(), **game):
        game.setdefault("game_type", "proton")
        return game_settings.legacy_fps_settings(game, mangohud_installed=installed,
                                                 global_env=global_env)

    def test_off_and_mangohud(self):
        # No Off any more: MangoHud caps when there is a limit (hidden with
        # the overlay off) and does nothing without one, as Off did.
        L = game_settings.FpsLimiter
        self.assertEqual(self.legacy(), (L.MANGOHUD, False, ""))
        self.assertEqual(self.legacy(fps_limit=60), (L.MANGOHUD, False, ""))
        self.assertEqual(self.legacy(mangohud_enabled=1), (L.MANGOHUD, True, ""))
        self.assertEqual(self.legacy(game_type="steam", mangohud_enabled=1, fps_limit=60),
                         (L.MANGOHUD, False, ""))
        # proton_fps only ever meant something on a Proton runner.
        self.assertEqual(self.legacy(game_type="native", proton_fps=1, fps_limit=60),
                         (L.MANGOHUD, False, ""))

    def test_proton_default_hud_becomes_mangohud_overlay(self):
        L = game_settings.FpsLimiter
        r = self.legacy(proton_fps=1, dxvk_hud_auto=1, env_vars=self.HUD + " FOO=1")
        self.assertEqual(r, (L.PROTON, True, "FOO=1"))
        # Rows older than the token showed the default HUD at launch.
        self.assertEqual(self.legacy(proton_fps=1, env_vars="FOO=1"), (L.PROTON, True, "FOO=1"))

    def test_proton_without_mangohud_keeps_the_dxvk_hud(self):
        L = game_settings.FpsLimiter
        r = self.legacy(installed=False, proton_fps=1, dxvk_hud_auto=1, env_vars=self.HUD)
        self.assertEqual(r, (L.PROTON, False, self.HUD))
        # The launch-time default gets written so it survives too.
        r = self.legacy(installed=False, proton_fps=1, env_vars="FOO=1")
        self.assertEqual(r, (L.PROTON, False, self.HUD + " FOO=1"))

    def test_proton_hud_you_set_or_removed_is_left_alone(self):
        L = game_settings.FpsLimiter
        for game, env in ((dict(dxvk_hud_auto=0), "FOO=1"),
                          (dict(), "DXVK_HUD=fps FOO=1"),
                          (dict(dxvk_hud_auto=1), "FOO=1 " + self.HUD)):
            with self.subTest(game=game, env=env):
                self.assertEqual(self.legacy(proton_fps=1, env_vars=env, **game),
                                 (L.PROTON, False, env))
        r = self.legacy(proton_fps=1, env_vars="FOO=1", global_env={"DXVK_HUD": "fps"})
        self.assertEqual(r, (L.PROTON, False, "FOO=1"))

    def test_saved_rows_read_the_new_columns(self):
        L = game_settings.FpsLimiter
        self.assertEqual(game_settings.fps_choice({"fps_limiter": 2, "fps_overlay": 1,
                                                   "mangohud_enabled": 0}), (L.PROTON, True))
        # 0 (the short-lived Off) and junk read as MangoHud.
        for value in (0, 9):
            self.assertEqual(game_settings.fps_choice({"fps_limiter": value}), (L.MANGOHUD, False))


class SteamOptionsTests(unittest.TestCase):
    def test_paste_preserves_quotes_and_wrapper_arguments(self):
        line = 'A="a b" -game gamemoderun -w %COMMAND% +fps 60 %command%'
        self.assertEqual(steam_options.split_paste(line, "-old", in_env=True),
                         ('A="a b" gamemoderun -w', "-game +fps 60 -old"))
        self.assertEqual(steam_options.split_paste("X=1", line, in_env=False),
                         ('X=1 A="a b" gamemoderun -w', "-game +fps 60"))
        self.assertIsNone(steam_options.split_paste("A=2", "-game", in_env=True))

    def test_legacy_and_invalid_settings(self):
        options, saved = steam_options.load_options('{"no_ntsync":1,"fsr4_ver":"4.0.2"}')
        self.assertTrue(saved)
        self.assertEqual(options["ntsync"], "off")
        self.assertEqual(options["fsr4_ver"], "1")
        options, _ = steam_options.load_options('{"no_esync":1,"env":"A=1"}')
        self.assertEqual(options["env"], "A=1 PROTON_NO_ESYNC=1")
        self.assertNotIn("no_esync", options)
        options, _ = steam_options.load_options('{"no_ntsync":1,"ntsync":"on"}')
        self.assertEqual(options["ntsync"], "on")
        for value in ("", "[]", "null", "{"):
            self.assertEqual(steam_options.load_options(value), (steam_options.DEFAULTS, False))

    def test_steam_overrides_and_one_command(self):
        probe = Mock()
        line = steam_options.build_line(dict(
            gamescope=1, hdr=1, fsr4_ver="1", gs_w="1920", gs_h="0", gs_r="bad",
            env='PROTON_USE_WAYLAND=1 PROTON_FSR4_UPGRADE=4.0.0 -windowed',
            args="%COMMAND% -skip"), probe)
        self.assertEqual(line, "DXVK_HDR=1 PROTON_UPSCALER_UPGRADE=1 PROTON_USE_WAYLAND=1 "
                         "PROTON_FSR4_UPGRADE=4.0.0 gamescope -W 1920 -f --hdr-enabled -- "
                         "%command% -windowed -skip")
        probe.assert_not_called()

    def test_hidden_fps_limit_and_explicit_disable(self):
        opts = dict(fps_limit=60, gamescope=1, env="MANGOHUD_CONFIG=read_cfg,gpu_temp")
        line = steam_options.build_line(opts, lambda: [90, 60])
        self.assertIn("MANGOHUD_CONFIG=read_cfg,gpu_temp,fps_limit=60+90+240,no_display=1", line)
        self.assertTrue(line.endswith("gamescope -f -- mangohud %command%"))
        opts["env"] = "MANGOHUD=0"
        self.assertNotIn("fps_limit", steam_options.build_line(opts, lambda: []))


class GameSettingsTests(unittest.TestCase):
    def test_automatic_backup_requirements(self):
        available = game_settings.auto_backup_available
        args = dict(installed=True, title="Demo", confirmed=False, has_paths=False)
        self.assertFalse(available(ludusavi=True, checked=False, **args))
        self.assertTrue(available(ludusavi=True, checked=True, **args))
        args["confirmed"] = True
        self.assertTrue(available(ludusavi=True, checked=False, **args))
        args["installed"] = False
        self.assertFalse(available(ludusavi=True, checked=False, **args))
        self.assertFalse(available(ludusavi=False, checked=False, **args))
        args["has_paths"] = True
        self.assertTrue(available(ludusavi=False, checked=False, **args))

    def test_legacy_locale_cleanup_preserves_individual_overrides(self):
        clean = game_settings.clean_game_env
        self.assertEqual(clean("LANG=ja_JP.UTF-8"), "LANG=ja_JP.UTF-8")
        self.assertEqual(clean("LANG=ja_JP.UTF-8 LC_ALL=ja_JP.UTF-8 LANGUAGE=ja_JP X=2"), "X=2")

    def test_storage_formats(self):
        self.assertEqual(game_settings.crop_value(["", "0", "-1", "x"]), "")
        self.assertEqual(game_settings.crop_value(["20", "0", "1", ""]), "20,0,1,0")
        self.assertEqual(game_settings.store_url(" example.org "), "https://example.org")
        self.assertEqual(game_settings.store_url(""), "")


class LibraryModelTests(unittest.TestCase):
    def test_category_count_excludes_hidden_but_includes_nonmatches(self):
        rows = [dict(id=1, name="Zed"), dict(id=2, name="Red"), dict(id=3, name="Solo"),
                dict(id=4, name="Red", hidden=1)]
        matches, total = library_model.filter_games(rows, "ED", hidden=False,
                                                   positions={1: 1, 2: 1, 3: 0, 4: 0})
        self.assertEqual([g["id"] for g in matches], [2, 1])
        self.assertEqual(total, 3)
        self.assertEqual(library_model.filter_games(rows, "", hidden=False, positions={}), ([], 0))

    def test_drag_rejects_stale_membership_and_keeps_unseen_slots(self):
        moved = library_model.move_before([1, 3], 1, -1)
        scope = [{"id": n} for n in (1, 2, 3)]
        self.assertEqual(library_model.replace_visible_slots(scope, moved), [3, 2, 1])
        self.assertIsNone(library_model.replace_visible_slots(scope[:2], moved))
        self.assertIsNone(library_model.move_before([1, 3], 1, 2))
