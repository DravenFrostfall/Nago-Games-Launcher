"""Launch regression checks. No installed runners, accounts or games needed."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from nago_launcher import config, launch, launch_build as build, launch_env, processes, protonfixes, runners
from nago_launcher.lifecycle import LaunchController, controller


class LaunchCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.exe = home / "Demo Game.exe"
        self.exe.touch()
        self.home = str(home)
        self.config = {"global_env": "LEVEL=global\nPROTON_NO_FSYNC=1\nWINEDLLOVERRIDES=dinput8=n,b"}
        self.game = dict(id=1, name="Demo", game_type="proton", exe_path=str(self.exe),
                         prefix_path=str(home / "prefix"), proton_path="GE-Proton",
                         launch_args='-a "b c"', use_wow64=1, use_wayland=1, no_ntsync=1,
                         video_decode_mode="winegstreamer",
                         env_vars='LEVEL="local text" PROTON_NO_FSYNC=0 HOME=/wrong '
                                  'WINEPREFIX=/wrong PROTONPATH=/wrong')
        self.peers = []
        self.mock(patch.dict(os.environ, {"HOME": self.home, "PATH": self.home}, clear=True))
        self.mock(patch.object(runners, "find_umu_run", return_value="/umu-run"))
        self.mock(patch.object(build, "_per_game_shader_cache_on", return_value=False))
        self.age = self.mock(patch.object(build, "_umu_since", return_value=None))
        self.local = self.mock(patch.object(build, "_newest_local_auto_proton", return_value="/local"))
        self.mock(patch.object(config, "CFG_PATH", home / "config.json"))
        self.mock(patch.object(config, "_config_cache", None))
        self.save = self.mock(patch.object(config, "_write_locked"))

    def mock(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def _prefix_peers_running(self, pfx, gid):
        return self.peers

    def _prefix_peer_runner_mismatch(self, *args):
        return []

    def plan(self, **updates):
        game = dict(self.game, **updates)
        self.assertIsNotNone(LaunchController._preflight_launch(self, game))
        prep = dict(gamescope_active=bool(game.get("gamescope_enabled")),
                    gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True)
        plan = build.new_plan(self, game, prep)
        build.fill_plan(self, plan)
        return plan


class LaunchTests(LaunchCase):
    def test_proton_switches_and_priority(self):
        self.peers = ["Utility"]
        p = self.plan()
        self.assertEqual(p.cmd, ["/umu-run", str(self.exe), "-a", "b c"])
        self.assertEqual(p.cwd, self.home)
        expected = dict(LEVEL="local text", HOME=self.home, PROTON_NO_FSYNC="0",
                        # The Utility runs in this prefix: no second Proton build in it.
                        PROTONPATH="/local", WINEPREFIX=self.game["prefix_path"],
                        PROTON_USE_WOW64="1", PROTON_MEDIA_FORCE_GST="1",
                        PROTON_ENABLE_WAYLAND="1", PROTONFIXES_DISABLE="1",
                        PROTON_NO_NTSYNC="1", PROTON_USE_NTSYNC="0", PROTON_VERB="runinprefix")
        for key, value in expected.items():
            self.assertEqual(p.env[key], value, key)
        self.assertIn("dinput8=n,b", p.env["WINEDLLOVERRIDES"])
        self.assertCountEqual(p.blocked, ["HOME", "WINEPREFIX", "PROTONPATH"])

    def test_missing_pin_uses_same_fallback_for_game_and_prefix(self):
        self.config["default_proton"] = build.UMU_DEFAULT_SENTINEL
        pin = str(Path(self.home) / "deleted" / "proton")
        with patch("nago_launcher.proton._closest_proton_install", return_value=None):
            plan = self.plan(proton_path=pin)
            utility = runners.windows_runner(pin, self.config)
        self.assertEqual(plan.runner, utility)
        self.assertIn("Settings default", utility.fallback_note)
        self.assertNotIn("PROTONPATH", plan.env)
        self.assertEqual(plan.cmd[0], "/umu-run")

    def test_windows_exe_on_native_entry_uses_proton_flags(self):
        plan = self.plan(game_type="native")
        self.assertEqual(plan.runner.kind, "umu")
        self.assertEqual(plan.env["PROTON_USE_WOW64"], "1")
        self.assertEqual(plan.env["HOME"], self.home)

    def test_nwjs_owns_windows_entry_and_allows_home(self):
        self.config["nwjs_path"] = "/nw"
        with patch.object(runners, "nwjs_runtime_ok", return_value=True), \
                patch.object(runners, "find_umu_run", side_effect=AssertionError):
            plan = self.plan(use_nwjs=1)
        self.assertEqual(plan.cmd[:2], ["/nw", self.home])
        self.assertEqual(plan.cmd[-2:], ["-a", "b c"])
        self.assertNotIn("PROTON_USE_WOW64", plan.env)
        self.assertEqual(plan.env["HOME"], "/wrong")

    def test_runner_rechecked_after_preparation(self):
        with patch.object(runners, "find_umu_run", side_effect=["/umu-run", None]):
            self.assertIsNotNone(LaunchController._preflight_launch(self, self.game))
            with self.assertRaisesRegex(runners.LaunchAbort, "umu-run"):
                build.new_plan(self, self.game, dict(gamescope_active=False))

    def test_prefix_maintenance_keeps_protonfixes_and_protects_prefix(self):
        runner = runners.windows_runner(build.UMU_DEFAULT_SENTINEL, self.config)
        raw = 'WINEPREFIX=/other PROTONPATH=bad HOME=/other KEY="a b"'
        with patch.dict(os.environ, PROTONFIXES_DISABLE="1", PROTONPATH="bad", GAMEID="bad"):
            env, blocked = launch_env.prefix_tool_env(runner, "/prefix", raw)
        self.assertCountEqual(blocked, ["HOME", "PROTONPATH", "WINEPREFIX"])
        self.assertEqual(env["KEY"], "a b")
        self.assertEqual(env["WINEPREFIX"], "/prefix")
        for key in ("PROTONFIXES_DISABLE", "GAMEID", "PROTONPATH", "PROTON_VERB"):
            self.assertNotIn(key, env)

    def test_installer_shares_drives_and_uses_busy_verb(self):
        runner = runners.windows_runner("GE-Proton", self.config)
        with patch("nago_launcher.tools._filesystem_share_root",
                   side_effect=lambda path: str(Path(path).parent)):
            env, _ = launch_env.prefix_tool_env(
                runner, "/data/prefix", "LANG=custom", exe="/usb/update.exe",
                also_share=("/disk/game", None), peers=["Demo"], japanese=True)
        self.assertEqual(env["STEAM_COMPAT_LIBRARY_PATHS"], "/data:/disk:/usb")
        self.assertEqual(env["PROTON_VERB"], "runinprefix")
        self.assertEqual(env["PROTONFIXES_DISABLE"], "1")
        self.assertEqual(env["LANG"], "custom")
        self.assertEqual(env["HOST_LC_ALL"], "ja_JP.UTF-8")

    def test_system_wine_prefix_tools_skip_umu_and_version_probe(self):
        with patch("shutil.which", return_value="/wine"), \
                patch("subprocess.run", side_effect=AssertionError), \
                patch.object(runners, "find_umu_run", side_effect=AssertionError):
            runner = runners.windows_runner(runners.SYSTEM_WINE_SENTINEL, self.config)
            env, _ = launch_env.prefix_tool_env(runner, "/prefix", "", exe="/setup.exe",
                                                peers=["Demo"], japanese=True)
        self.assertEqual(runner.binary, "/wine")
        self.assertEqual(env["WINEPREFIX"], "/prefix")
        self.assertEqual(env["LC_ALL"], "ja_JP.UTF-8")
        self.assertNotIn("PROTON_VERB", env)
        self.assertNotIn("PROTONPATH", env)

    def test_steam_handoff_uses_first_available_command(self):
        for available in (["steam", "steam-runtime"], ["steam-runtime"], ["xdg-open"]):
            with self.subTest(available=available), patch(
                    "shutil.which", side_effect=lambda name: "/" + name if name in available else None):
                plan = self.plan(game_type="steam", exe_path="123")
                command = available[0] if available[0] == "xdg-open" else "/" + available[0]
                self.assertEqual(plan.cmd, [command, "steam://rungameid/123"])
                self.assertNotIn("PROTON_USE_WOW64", plan.env)

    def test_update_schedule_and_overrides(self):
        p = self.plan()
        self.assertEqual(p.umu_checks, ["runtime", "GE-Proton"])
        self.local.assert_not_called()
        self.save.assert_not_called()
        self.assertEqual(self.plan(env_vars="UMU_RUNTIME_UPDATE=0").umu_checks, ["GE-Proton"])
        self.age.return_value = 10
        p = self.plan()
        self.assertEqual(p.env["PROTONPATH"], "/local")
        self.assertEqual(p.env["UMU_RUNTIME_UPDATE"], "0")
        self.assertFalse(p.umu_checks)
        p = self.plan(env_vars="UMU_RUNTIME_UPDATE=1 PROTONFIXES_DISABLE=0")
        self.assertEqual(p.env["UMU_RUNTIME_UPDATE"], "1")
        self.assertEqual(p.env["PROTONFIXES_DISABLE"], "0")
        self.local.return_value = ""
        self.assertEqual(self.plan().umu_checks, ["GE-Proton"])

    def test_optiscaler_needs_nagos_copy(self):
        (Path(self.home) / "wine").touch(mode=0o755)
        with patch.object(build, "_scale_dpi", return_value=96), \
                patch.object(build, "optiscaler_installed_dir", return_value=None) as installed, \
                patch.object(build, "_optiscaler_nago") as deploy:
            for setting in ("dxgi.dll+proton", "dxgi.dll"):
                p = self.plan(is_tool=1, proton_path=runners.SYSTEM_WINE_SENTINEL,
                              optiscaler_dll=setting)
                self.assertEqual(p.runner.kind, "wine")
                self.assertNotIn("PROTON_USE_OPTISCALER", p.env)
                self.assertNotIn("PROTON_OPTISCALER_NAME", p.env)
            deploy.assert_not_called()
            installed.return_value = Path(self.home)
            p = self.plan(is_tool=1, proton_path=runners.SYSTEM_WINE_SENTINEL,
                          optiscaler_dll="dxgi.dll")
            deploy.assert_called_once_with(p, "dxgi.dll")

    def test_system_wine_does_not_run_version_probes(self):
        wine = Path(self.home) / "wine"
        wine.touch(mode=0o755)
        with patch.object(build, "_scale_dpi", return_value=96), patch("subprocess.run") as run:
            p = self.plan(is_tool=1, proton_path=runners.SYSTEM_WINE_SENTINEL)
            run.assert_not_called()
        self.assertEqual(p.cmd[0], str(wine))
        self.assertEqual(p.env["WINEPREFIX"], self.game["prefix_path"])
        self.assertNotIn("PROTONPATH", p.env)
        self.assertFalse(p.umu_checks)

    def test_upscaling_moves_only_visible_hud_and_requires_binary(self):
        with patch("shutil.which", side_effect=lambda name: "/" + name):
            for visible in (0, 1):
                p = self.plan(upscale_enabled=1, mangohud_enabled=visible, fps_limit=30)
                for env in (p.env, p.upscale_env):
                    self.assertIn("fps_limit=30", env["MANGOHUD_CONFIG"])
                self.assertIn("no_display=1", p.env["MANGOHUD_CONFIG"])
                self.assertEqual("no_display" in p.upscale_env["MANGOHUD_CONFIG"], not visible)
        with patch("shutil.which", side_effect=lambda name: None if name == "upscale" else "/" + name):
            for enabled in (0, 1):
                p = self.plan(upscale_enabled=enabled, mangohud_enabled=1, fps_limit=30)
                self.assertNotIn("no_display", p.env["MANGOHUD_CONFIG"])
                self.assertFalse(p.upscale_env)

    def test_old_double_selection_uses_proton_only(self):
        # A row the migration hasn't converted: both old switches on meant
        # Proton owned the cap. Without MangoHud installed there's no overlay.
        for kind in ("proton", "gog"):
            for fps in (0, 60):
                with self.subTest(kind=kind, fps=fps):
                    p = self.plan(game_type=kind, proton_fps=1, fps_limit=fps, mangohud_enabled=1,
                                  env_vars="DXVK_FRAME_RATE=45 VKD3D_FRAME_RATE=50 "
                                           "MANGOHUD_CONFIG=read_cfg,gpu_temp,fps_limit=30+90")
                    # What you typed wins over the dropdown (as MANGOHUD=0 does).
                    self.assertEqual(p.env["DXVK_FRAME_RATE"], "45")
                    self.assertEqual(p.env["VKD3D_FRAME_RATE"], "50")
                    self.assertFalse(p.mh_on)
                    self.assertNotIn("MANGOHUD", p.env)
                    self.assertNotIn("DXVK_HUD", p.env)

    def test_proton_limiter_never_sets_dxvk_hud(self):
        # The HUD is the Overlay switch (MangoHud) now; DXVK_HUD is yours to type.
        p = self.plan(fps_limiter=2, fps_overlay=0, fps_limit=60)
        self.assertNotIn("DXVK_HUD", p.env)
        p = self.plan(fps_limiter=2, fps_limit=60, env_vars="DXVK_HUD=fps")
        self.assertEqual(p.env["DXVK_HUD"], "fps")
        # A MANGOHUD=1 you typed is no longer switched off in Proton mode.
        p = self.plan(fps_limiter=2, fps_overlay=0, fps_limit=60, env_vars="MANGOHUD=1")
        self.assertEqual(p.env["MANGOHUD"], "1")
        self.assertFalse(p.mh_on)

    def test_proton_limiter_with_overlay_runs_mangohud_uncapped(self):
        p = self.plan(fps_limiter=2, fps_overlay=1, fps_limit=60)
        self.assertEqual(p.env["DXVK_FRAME_RATE"], "60")
        self.assertEqual(p.env["VKD3D_FRAME_RATE"], "60")
        self.assertTrue(p.mh_on)
        self.assertEqual(p.env["MANGOHUD"], "1")
        cfg = p.env.get("MANGOHUD_CONFIG", "")
        self.assertNotIn("fps_limit=60", cfg)
        self.assertNotIn("no_display", cfg)

    def test_proton_limiter_starts_a_mangohud_conf_list_unlimited(self):
        # fps_limit in MangoHud.conf would add a second cap on top of DXVK's.
        conf = Path(self.home) / ".config" / "MangoHud" / "MangoHud.conf"
        conf.parent.mkdir(parents=True)
        conf.write_text("fps_limit=45,90\n")
        p = self.plan(fps_limiter=2, fps_overlay=1, fps_limit=60)
        self.assertEqual(p.env["DXVK_FRAME_RATE"], "60")
        self.assertIn("fps_limit=0+45+90", p.env["MANGOHUD_CONFIG"])

    def test_typed_mangohud_cap_replaces_proton_cap_when_overlay_on(self):
        env = "MANGOHUD_CONFIG=read_cfg,fps_limit=45"
        p = self.plan(fps_limiter=2, fps_overlay=1, fps_limit=60, env_vars=env)
        self.assertNotIn("DXVK_FRAME_RATE", p.env)
        self.assertNotIn("DXVK_CONFIG", p.env)
        self.assertIn("fps_limit=45", p.env["MANGOHUD_CONFIG"])
        # Overlay off: NAGO doesn't load MangoHud, so Proton still caps.
        p = self.plan(fps_limiter=2, fps_overlay=0, fps_limit=60, env_vars=env)
        self.assertEqual(p.env["DXVK_FRAME_RATE"], "60")

    def test_mangohud_limiter_hides_its_hud_with_the_overlay_off(self):
        for overlay in (0, 1):
            with self.subTest(overlay=overlay):
                p = self.plan(fps_limiter=1, fps_overlay=overlay, fps_limit=30)
                self.assertTrue(p.mh_on)
                self.assertIn("fps_limit=30", p.env["MANGOHUD_CONFIG"])
                self.assertEqual("no_display=1" in p.env["MANGOHUD_CONFIG"], not overlay)
                self.assertNotIn("DXVK_FRAME_RATE", p.env)
        # MANGOHUD=0 you typed keeps the hidden limiter from loading.
        p = self.plan(fps_limiter=1, fps_overlay=0, fps_limit=30, env_vars="MANGOHUD=0")
        self.assertFalse(p.mh_on)

    def test_no_fps_cap_is_off(self):
        # "No FPS cap" is what the old Off segment did.
        p = self.plan(fps_limiter=1, fps_overlay=1, fps_limit=0)
        self.assertTrue(p.mh_on)
        self.assertNotIn("DXVK_FRAME_RATE", p.env)
        p = self.plan(fps_limiter=1, fps_overlay=0, fps_limit=0)
        self.assertFalse(p.mh_on)
        self.assertNotIn("MANGOHUD", p.env)

    def test_proton_limiter_sets_only_a_cap(self):
        # Unlimited sets nothing: DXVK_FRAME_RATE=0 would also lift the caps
        # DXVK's own game profiles keep on physics-sensitive games.
        p = self.plan(fps_limiter=2, fps_limit=0)
        self.assertNotIn("DXVK_FRAME_RATE", p.env)
        self.assertNotIn("VKD3D_FRAME_RATE", p.env)
        p = self.plan(fps_limiter=2, fps_limit=60, env_vars="VKD3D_FRAME_RATE=40")
        self.assertEqual(p.env["DXVK_FRAME_RATE"], "60")
        self.assertEqual(p.env["VKD3D_FRAME_RATE"], "40")
        self.assertNotIn("DXVK_CONFIG", self.plan(fps_limiter=2, fps_limit=0).env)

    def test_proton_limiter_caps_dxvk_3_through_its_config(self):
        # DXVK 3.0 dropped DXVK_FRAME_RATE; only its config caps now.
        cap = "dxgi.maxFrameRate = {0}; d3d9.maxFrameRate = {0}"
        p = self.plan(fps_limiter=2, fps_limit=60)
        self.assertEqual(p.env["DXVK_CONFIG"], cap.format(60))
        # A typed DXVK_FRAME_RATE is your value: it reaches DXVK 3 too.
        p = self.plan(fps_limiter=2, fps_limit=60, env_vars="DXVK_FRAME_RATE=45")
        self.assertEqual(p.env["DXVK_CONFIG"], cap.format(45))
        # Your own DXVK_CONFIG keeps its other settings; its own cap wins.
        p = self.plan(fps_limiter=2, fps_limit=60,
                      env_vars='DXVK_CONFIG="dxgi.syncInterval = 0;"')
        self.assertEqual(p.env["DXVK_CONFIG"], "dxgi.syncInterval = 0; " + cap.format(60))
        p = self.plan(fps_limiter=2, fps_limit=60,
                      env_vars='DXVK_CONFIG="dxgi.maxFrameRate = 30"')
        self.assertEqual(p.env["DXVK_CONFIG"], "dxgi.maxFrameRate = 30; d3d9.maxFrameRate = 60")
        for cfg, expected in (
            ("d3d9.maxFrameRate=30", "d3d9.maxFrameRate=30; dxgi.maxFrameRate = 60"),
            ("dxgi.maxFrameRate=0; d3d9.maxFrameRate=40", "dxgi.maxFrameRate=0; d3d9.maxFrameRate=40"),
            ("dxgi.maxFrameLatency=2", "dxgi.maxFrameLatency=2; " + cap.format(60)),
        ):
            with self.subTest(cfg=cfg):
                p = self.plan(fps_limiter=2, fps_limit=60, env_vars=f'DXVK_CONFIG="{cfg}"')
                self.assertEqual(p.env["DXVK_CONFIG"], expected)
        # Not Proton mode: NAGO leaves DXVK_CONFIG alone.
        self.assertNotIn("DXVK_CONFIG", self.plan(fps_limiter=1, fps_limit=60).env)

    def test_wined3d_keeps_mangohud_limiter(self):
        p = self.plan(use_wined3d=1, fps_limiter=2, fps_overlay=0, fps_limit=30)
        self.assertNotIn("DXVK_FRAME_RATE", p.env)
        self.assertNotIn("VKD3D_FRAME_RATE", p.env)
        self.assertIn("fps_limit=30", p.env["MANGOHUD_CONFIG"])
        self.assertIn("no_display=1", p.env["MANGOHUD_CONFIG"])

    def test_gamescope_and_mangohud_order(self):
        with patch("shutil.which", side_effect=lambda name: "/" + name):
            p = self.plan(game_type="gog", gamescope_enabled=1, hdr_enabled=1,
                          mangohud_enabled=1, fsr4_upgrade="1")
        self.assertEqual(p.cmd[0], "/gamescope")
        self.assertEqual(p.cmd[-7:-3], ["--hdr-enabled", "--", "/mangohud", "/umu-run"])
        self.assertEqual(p.env["DXVK_HDR"], "1")
        self.assertEqual(p.env["PROTON_ENABLE_WAYLAND"], "0")
        self.assertEqual(p.env["PROTON_FSR4_UPGRADE"], "1")

    def test_independent_probes_overlap_but_hook_precedes_comet(self):
        game = dict(self.game, game_type="gog", use_comet=1, gamescope_enabled=1, hdr_enabled=1)
        self.mock(patch.object(launch, "COMET_BIN", self.exe))
        self.mock(patch.object(launch, "gog_refresh_due", return_value=True))
        self.mock(patch.object(launch, "gamescope_hdr_cached", return_value=False))
        self.mock(patch("shutil.which", return_value="/gamescope"))
        self.mock(patch.object(launch, "_hdr_tool_choice", return_value=(False, False)))
        for hook in ("", "user-command"):
            with self.subTest(hook=hook):
                barrier = threading.Barrier(2 if hook else 3, timeout=2)
                order = []

                def probe():
                    barrier.wait()
                    return True

                def comet(config):
                    order.append("comet")
                    return None, ""

                worker = launch._LaunchPrepWorker(dict(game, pre_launch_cmd=hook),
                                                  config={"comet_username": "test"})
                results = []
                worker.ready.connect(results.append)
                with (patch.object(launch, "comet_port_in_use", return_value=False),
                      patch.object(launch, "_gamescope_resolution", probe),
                      patch.object(launch, "_gamescope_supports_hdr", probe),
                      patch.object(launch, "gog_tokens", side_effect=probe) as login,
                      patch.object(launch, "spawn_comet", comet),
                      patch.object(launch, "_run_hook", side_effect=lambda *a, **k: order.append("hook"))):
                    worker.run()
                self.assertEqual(order, ["hook", "comet"] if hook else ["comet"])
                self.assertTrue(results[0]["gamescope_hdr_ok"])
                self.assertEqual(login.call_count, 0 if hook else 1)

    def test_failed_runner_does_not_spend_daily_check(self):
        plan = self.plan()
        for code in (1, 0):
            with self.subTest(exit_code=code):
                proc = Mock()
                proc.poll.return_value = code
                page = Mock()
                done = threading.Event()
                page._timing_result.emit.side_effect = lambda *_: done.set()
                now = time.monotonic()
                LaunchController._observe_startup(page, plan, proc, now, now)
                self.assertTrue(done.wait(2))
                if code:
                    page._umu_started.emit.assert_not_called()
                else:
                    page._umu_started.emit.assert_called_once_with(["runtime", "GE-Proton"])

    def test_diagnostics_wait_for_runner_and_ignore_old_results(self):
        page = Mock()
        started = threading.Event()
        finished = threading.Event()
        page._clash_result.emit.side_effect = lambda *_: finished.set()
        with (patch.object(controller, "locked_folder_warnings", return_value=["warning"]) as scan,
              patch("nago_launcher.case_clash.game_root", return_value=None)):
            plan = self.plan()
            LaunchController._launch_diagnostics(page, plan, started)
            scan.assert_not_called()
            started.set()
            self.assertTrue(finished.wait(2))
            scan.assert_called_once_with(self.game["prefix_path"], self.home)
        args = page._clash_result.emit.call_args.args
        with patch.object(controller._NAGOLog, "launch") as write:
            LaunchController._clash_store(page, *args)
            write.assert_called_once_with("warning")
            write.reset_mock()
            LaunchController._clash_store(page, args[0] - 1, *args[1:])
            write.assert_not_called()


class LaunchTimelineTests(unittest.TestCase):
    """The per-launch timeline of Windows programs (lifecycle/timeline.py)."""

    def test_store_launcher_chain_marks_observed_gaps(self):
        from nago_launcher.lifecycle.timeline import LaunchTimeline
        tl = LaunchTimeline(100.0, 100.1, "RDR2.exe")
        tl.snapshot([(5, "c:\\program files\\rockstar games\\launcher\\launcherpatcher.exe")])
        new = tl.observe(102.0, [(5, "c:\\x\\launcherpatcher.exe"), (10, "c:\\games\\rdr2\\rdr2.exe")])
        self.assertEqual(new, [10])
        tl.observe(120.0, [(10, "c:\\games\\rdr2\\rdr2.exe"),
                           (11, "c:\\program files\\rockstar games\\launcher\\launcher.exe"),
                           (12, "c:\\program files\\rockstar games\\launcher\\launcher.exe")])
        tl.observe(126.0, [(13, "c:\\games\\rdr2\\rdr2.exe")])
        tl.graphics(131.0, "rdr2.exe", "dx12")
        tl.graphics(140.0, "rdr2.exe", "vk")      # only the first sighting counts
        lines = tl.lines("Red Dead Redemption 2")
        self.assertEqual(lines[0], "timeline       Red Dead Redemption 2, seconds after Play:")
        body = "\n".join(lines)
        self.assertEqual(body.count("launcher.exe"), 1)          # browser subprocesses fold
        self.assertIn("rdr2.exe (started again)", body)
        self.assertIn("graphics up: rdr2.exe · DirectX 12", body)
        self.assertNotIn("Vulkan", body)
        self.assertIn("+20.0 s   launcher.exe [Rockstar]   (18.0 s since previous event, longest so far)", body)
        self.assertEqual(lines[-1], "  already running in the prefix: launcherpatcher.exe [Rockstar]")
        self.assertEqual(tl.lines("Game"), [])

    def test_no_mark_when_every_step_is_quick(self):
        from nago_launcher.lifecycle.timeline import LaunchTimeline
        tl = LaunchTimeline(0.0, 0.1, "game.exe")
        tl.observe(1.5, [(1, "c:\\g\\game.exe")])
        tl.graphics(3.0, "game.exe", "dx11")
        self.assertFalse(any("longest" in l for l in tl.lines("G")))

    def test_late_rockstar_handoff_does_not_change_session_targets(self):
        from nago_launcher.lifecycle import timeline, windows
        page = Mock(_windows={}, _dx_watch={})
        plan = Mock(pfx="/test-prefix", prep={"wine_before": ("/test-prefix", [])},
                    game={"id": 1, "name": "RDR2", "exe_path": "/games/RDR2.exe"})
        proc = Mock(pid=999)
        proc.poll.return_value = None
        game = (40, r"z:\games\rdr2.exe")
        client = (30, r"c:\program files\rockstar games\launcher\launcher.exe")
        helper = (31, r"c:\rockstar games\social club\socialclubhelper.exe")
        other = (50, r"z:\games\editor.exe")
        # A late helper appears while the original exe is still running.
        # The old watcher stopped reporting at +13 s.
        clock = [2.6, 13, 16, 21, 26, 32, 90, 150, 166, 242]
        snapshots = [[game], [game], OSError("transient"), [game, client, other],
                     [game, client, helper], [client, helper], [client, helper],
                     [client, (42, game[1])], [client, (42, game[1])]]
        live = {40, 42}
        targets = []

        def step(_):
            session = page._windows[1]
            targets.append(session.targets)
            if len(targets) == 5:
                live.remove(40)
            if len(targets) == len(clock):
                session.stop.set()

        def run(*, target, **kwargs):
            page._windows[1].stop.wait = step
            return Mock(start=target)

        sample = Mock(api="vk", launcher=False)
        sample.name = b"rdr2.exe"
        with (patch.object(timeline.threading, "Thread", side_effect=run),
              patch.object(timeline, "time") as timer,
              patch.object(timeline, "_NAGOLog"),
              patch.object(windows, "birth", side_effect=lambda pid: pid if pid in live else None),
              patch.object(windows, "mangohud_launchers_in_prefix", return_value=["Rockstar"]),
              patch.object(timeline, "_dx_scan_maps", side_effect=[sample, sample, None, sample]) as maps,
              patch.object(timeline, "_wine_procs_by_prefix",
                           side_effect=[v if isinstance(v, OSError) else {"/test-prefix": v}
                                        for v in snapshots]) as scans):
            timer.monotonic.side_effect = clock
            timeline.LaunchTimelineWatch._observe_timeline(page, plan, proc, 0, 0.1)
        self.assertFalse(page._windows[1].failed)
        self.assertEqual(len(targets), len(clock))
        self.assertEqual(targets[:5], [((40, 40),)] * 5)
        self.assertEqual(targets[-1], ((42, 42),))
        self.assertEqual(scans.call_count, len(snapshots))
        self.assertEqual(maps.call_count, 4)
        body = "\n".join(line for call in page._timeline_result.emit.call_args_list
                         for line in call.args[1])
        self.assertEqual(body.count("NAGO started"), 1)
        self.assertEqual(body.count("graphics up: rdr2.exe · Vulkan"), 2)
        self.assertIn("+21.0 s   launcher.exe [Rockstar]", body)
        self.assertIn("+26.0 s   socialclubhelper.exe [Rockstar]", body)
        self.assertIn("+32.0 s   rdr2.exe no longer seen", body)
        self.assertIn("+150.0 s   rdr2.exe (started again)", body)
        self.assertIn("+166.0 s   graphics up: rdr2.exe", body)
        self.assertNotIn("editor.exe", body)
        self.assertNotIn("runner exited", body)

    def test_startup_milestones_all_measure_from_play(self):
        page = Mock()
        plan = Mock(gtype="proton", game={"exe_path": "/games/RDR2.exe"},
                    umu_bin="umu-run", umu_checks=[], pfx=None)
        proc = Mock(pid=999)
        proc.poll.return_value = None
        with (patch.object(controller.threading, "Thread",
                           side_effect=lambda **kw: Mock(start=kw["target"])),
              patch.object(controller, "time") as clock,
              patch.object(controller, "_proc_tree_pids", return_value=[10, 11, 12]),
              patch.object(controller, "open") as comm):
            clock.monotonic.side_effect = [101, 102, 103, 104]
            comm.return_value.__enter__.return_value.read.side_effect = [
                b"bwrap", b"wine64", b"RDR2.exe"]
            LaunchController._observe_startup(page, plan, proc, 100, 101)
        summary = page._timing_result.emit.call_args.args[1]
        self.assertIn("after Play: runner +1.000s", summary)
        self.assertIn("container +2.00s · Wine +3.00s · executable +4.00s", summary)

    def test_timeline_labels_are_diagnostic_only(self):
        from nago_launcher.programs import launcher_kind, launcher_label
        for path, label in ((r"c:\games\launcher.exe", ""), ("Agent.exe", ""),
                            (r"C:\Battle.net\Agent\Agent.exe", "Battle.net"),
                            ("UbisoftConnect.exe", "Ubisoft"), ("EAApp.exe", ""),
                            ("EADesktop.exe", "EA"), ("GalaxyClient.exe", "GOG"),
                            ("EpicWebHelper.exe", "Epic"), ("SocialClubHelper.exe", "Rockstar")):
            self.assertEqual(launcher_label(path), label)
        self.assertFalse(launcher_kind("SocialClubHelper.exe"))

    def test_watch_logs_once_renderer_is_up(self):
        from nago_launcher.lifecycle import timeline
        page = Mock()
        done = threading.Event()
        page._timeline_result.emit.side_effect = lambda *_: done.set()
        page._windows, page._dx_watch = {}, {}
        plan = Mock(pfx="/pfx", prep={"wine_before": ("/pfx", [])},
                    game={"id": 1, "name": "Demo", "exe_path": "/g/Game.exe"})
        plan.proc = Mock()
        plan.proc.poll.return_value = None
        calls = {"n": 0}

        def procs(_want, **kwargs):
            calls["n"] += 1
            return {"/pfx": [(os.getpid(), "z:\\g\\game.exe")]}

        sample = Mock(api="dx11", launcher=False, name=b"game.exe")
        sample.name = b"game.exe"
        with (patch.object(timeline, "_wine_procs_by_prefix", side_effect=procs),
              patch.object(timeline, "_norm_prefix_path", side_effect=lambda p: p),
              patch.object(timeline, "_dx_scan_maps", return_value=sample),
              patch.object(timeline, "TIMELINE_SETTLE_S", 0.0)):
            now = time.monotonic()
            timeline.LaunchTimelineWatch._observe_timeline(page, plan, plan.proc, now, now)
            self.assertTrue(done.wait(5))
            page._windows[1].stop.set()
        token, lines = page._timeline_result.emit.call_args.args
        body = "\n".join(lines)
        self.assertIn("game.exe", body)
        self.assertIn("graphics up: game.exe · DirectX 11", body)
        self.assertNotIn("already running", body)

    def test_watch_reports_runner_exit(self):
        from nago_launcher.lifecycle import timeline
        page = Mock()
        done = threading.Event()
        page._timeline_result.emit.side_effect = lambda *_: done.set()
        page._windows, page._dx_watch = {}, {}
        plan = Mock(pfx="/pfx", prep={"wine_before": ("/pfx", [])},
                    game={"id": 1, "name": "Demo", "exe_path": "/g/Game.exe"})
        proc = Mock()
        proc.poll.return_value = 1
        with (patch.object(timeline, "_wine_procs_by_prefix", return_value={"/pfx": []}),
              patch.object(timeline, "_norm_prefix_path", side_effect=lambda p: p)):
            now = time.monotonic()
            timeline.LaunchTimelineWatch._observe_timeline(page, plan, proc, now, now)
            self.assertTrue(done.wait(5))
        self.assertIn("runner exited", page._timeline_result.emit.call_args.args[1][-1])

    def test_store_writes_launch_log_only_for_current_launch(self):
        from nago_launcher.lifecycle import timeline
        page = Mock()
        with (patch.object(timeline._NAGOLog, "launch") as launch_w,
              patch.object(timeline._NAGOLog, "session") as session_w):
            gen = timeline._NAGOLog.launch_generation
            timeline.LaunchTimelineWatch._store_timeline(page, gen, ["a", "b"])
            self.assertEqual(launch_w.call_count, 2)
            launch_w.reset_mock()
            timeline.LaunchTimelineWatch._store_timeline(page, gen - 1, ["a"])
            launch_w.assert_not_called()
            self.assertEqual(session_w.call_count, 3)


DATABASE = """TITLE,STORE,CODENAME,UMU_ID,COMMON ACRONYM (Optional),NOTE (Optional)
"Witcher, The",gog,1207664643,umu-292030,,
Witcher Epic,egs,Heather,umu-292030,,
No Fix,gog,555,umu-777,,
"""


class ProtonfixTests(LaunchCase):
    """GOG and Epic games with a fix in a made-up Proton build."""

    def setUp(self):
        super().setUp()
        self.build = Path(self.home) / "GE-Proton"
        for store in ("gog", "egs"):
            folder = self.build / "protonfixes" / f"gamefixes-{store}"
            folder.mkdir(parents=True)
            (folder / "umu-292030.py").touch()
        (self.build / "protonfixes" / "umu-database.csv").write_text(DATABASE)
        self.mock(patch.object(build, "local_proton_build", return_value=str(self.build)))
        self.folder = Path(self.home)

    def gog(self, game_id):
        (self.folder / f"goggame-{game_id}.info").write_text(
            json.dumps({"gameId": game_id, "rootGameId": game_id}))

    def assertFix(self, plan, store):
        self.assertEqual((plan.env["GAMEID"], plan.env["STORE"], plan.env["PROTONFIXES_DISABLE"]),
                         ("umu-292030", store, "0"))
        self.assertTrue(plan.protonfix)

    def assertOff(self, plan, disable="1"):
        self.assertNotIn("GAMEID", plan.env)
        self.assertNotIn("STORE", plan.env)
        self.assertEqual(plan.env["PROTONFIXES_DISABLE"], disable)

    def test_gog_game_is_matched_by_its_folder_or_saved_id(self):
        self.assertFix(self.plan(game_type="gog", gog_id="1207664643"), "gog")
        self.gog("1207664643")
        with patch("nago_launcher.stores._resolve_gog_title", side_effect=AssertionError):
            self.assertFix(self.plan(), "gog")

    def test_games_without_a_fix_start_as_before(self):
        self.assertOff(self.plan())
        self.gog("555")                     # in the list, but no script for it
        self.assertOff(self.plan())
        self.assertOff(self.plan(gog_id="1207664643", is_tool=1))

    def test_switch_and_typed_variable(self):
        game = dict(gog_id="1207664643")
        self.assertOff(self.plan(**game, env_vars="PROTONFIXES_DISABLE=1"))
        self.config["global_env"] = "PROTONFIXES_DISABLE=1"
        self.assertOff(self.plan(**game))
        self.config["global_env"] = ""
        self.mock(patch.object(config, "_config_cache", {"protonfixes": False}))
        self.assertOff(self.plan(**game))
        self.assertFix(self.plan(**game, env_vars="PROTONFIXES_DISABLE=0"), "gog")

    def test_your_gameid_cannot_pick_another_fix(self):
        plan = self.plan(gog_id="1207664643", env_vars="GAMEID=umu-1 STORE=egs")
        self.assertFix(plan, "gog")
        self.assertCountEqual(plan.blocked, ["GAMEID", "STORE"])

    def test_prefix_in_use_skips_the_fix(self):
        self.peers = ["Utility"]
        self.assertOff(self.plan(gog_id="1207664643"))

    def test_builds_without_fixes(self):
        game = dict(self.game, gog_id="1207664643")
        script = self.build / "proton"
        script.touch()
        self.assertEqual(protonfixes.find_fix(game, str(script)).store, "gog")
        for missing in ("", self.home, str(self.build / "deleted")):
            self.assertIsNone(protonfixes.find_fix(game, missing))
        (self.build / "protonfixes" / "umu-database.csv").unlink()
        self.assertIsNone(protonfixes.find_fix(game, str(self.build)))

    def test_epic_folder_with_dlc_and_a_damaged_file(self):
        store = self.folder / ".egstore"
        store.mkdir()
        (store / "a.mancpn").write_text("{damaged")
        (store / "b.mancpn").write_text(json.dumps({"AppName": "SomeDLC"}))
        self.assertOff(self.plan())
        (store / "c.mancpn").write_text(json.dumps({"AppName": "Heather"}))
        self.assertFix(self.plan(), "egs")

    def test_epic_game_installed_by_heroic(self):
        listed = self.folder / ".config/heroic/legendaryConfig/legendary/installed.json"
        listed.parent.mkdir(parents=True)
        listed.write_text(json.dumps({"Heather": {"install_path": self.home + "/other"}}))
        self.assertOff(self.plan())
        listed.write_text(json.dumps({"Broken": None, "Heather": {"install_path": self.home}}))
        self.assertOff(self.plan())         # a damaged list never stops a launch
        listed.write_text(json.dumps({"Heather": {"install_path": self.home}}))
        self.assertFix(self.plan(), "egs")


class SteamCopyTests(unittest.TestCase):
    def test_umu_game_is_not_the_steam_copy(self):
        def environ(**values):
            return b"\0".join(os.fsencode(f"{k}={v}") for k, v in values.items())
        appid = processes._steam_env_appid
        self.assertEqual(appid(environ(A="1", SteamAppId="292030")), "292030")
        self.assertEqual(appid(environ(SteamAppId="292030", UMU_ID="umu-292030")), "")
        self.assertEqual(appid(environ(UMU_ID="umu-292030", SteamAppId="292030")), "")
        self.assertEqual(appid(b""), "")
