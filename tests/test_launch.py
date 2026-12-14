"""Launch regression checks. No installed runners, accounts or games needed."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from nago_launcher import config, launch, launch_build as build, library_page
from nago_launcher.library_page import LibraryPage


class LaunchTests(unittest.TestCase):
    _parse_env_vars = staticmethod(LibraryPage._parse_env_vars)
    _parse_launch_args = staticmethod(LibraryPage._parse_launch_args)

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
        self.mock(patch.object(build, "find_umu_run", return_value="/umu-run"))
        self.mock(patch.object(library_page, "find_umu_run", return_value="/umu-run"))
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
        self.assertIsNotNone(LibraryPage._preflight_launch(self, game))
        prep = dict(gamescope_active=bool(game.get("gamescope_enabled")),
                    gamescope_res=(1920, 1080, 60), gamescope_hdr_ok=True)
        plan = build.new_plan(self, game, prep)
        build.fill_plan(self, plan)
        return plan

    def test_proton_switches_and_priority(self):
        self.peers = ["Utility"]
        p = self.plan()
        self.assertEqual(p.cmd, ["/umu-run", str(self.exe), "-a", "b c"])
        self.assertEqual(p.cwd, self.home)
        expected = dict(LEVEL="local text", HOME=self.home, PROTON_NO_FSYNC="0",
                        PROTONPATH="GE-Proton", WINEPREFIX=self.game["prefix_path"],
                        PROTON_USE_WOW64="1", PROTON_MEDIA_FORCE_GST="1",
                        PROTON_ENABLE_WAYLAND="1", PROTONFIXES_DISABLE="1",
                        PROTON_NO_NTSYNC="1", PROTON_USE_NTSYNC="0", PROTON_VERB="runinprefix")
        for key, value in expected.items():
            self.assertEqual(p.env[key], value, key)
        self.assertIn("dinput8=n,b", p.env["WINEDLLOVERRIDES"])
        self.assertCountEqual(p.blocked, ["HOME", "WINEPREFIX", "PROTONPATH"])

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

    def test_system_wine_does_not_run_version_probes(self):
        wine = Path(self.home) / "wine"
        wine.touch(mode=0o755)
        with patch.object(build, "_scale_dpi", return_value=96), patch("subprocess.run") as run:
            p = self.plan(is_tool=1, proton_path=build.SYSTEM_WINE_SENTINEL)
            run.assert_not_called()
        self.assertEqual(p.cmd[0], str(wine))
        self.assertEqual(p.env["WINEPREFIX"], self.game["prefix_path"])
        self.assertNotIn("PROTONPATH", p.env)
        self.assertFalse(p.umu_checks)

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
                with (patch.object(launch, "_gamescope_resolution", probe),
                      patch.object(launch, "_gamescope_supports_hdr", probe),
                      patch.object(launch, "gog_tokens", side_effect=probe) as login,
                      patch.object(launch, "spawn_comet", comet),
                      patch("subprocess.run", side_effect=lambda *a, **k: order.append("hook"))):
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
                LibraryPage._observe_startup(page, plan, proc, now, now)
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
        with (patch.object(library_page, "locked_folder_warnings", return_value=["warning"]) as scan,
              patch("nago_launcher.case_clash.game_root", return_value=None)):
            plan = self.plan()
            LibraryPage._launch_diagnostics(page, plan, started)
            scan.assert_not_called()
            started.set()
            self.assertTrue(finished.wait(2))
            scan.assert_called_once_with(self.game["prefix_path"], self.home)
        args = page._clash_result.emit.call_args.args
        with patch.object(library_page._NAGOLog, "launch") as write:
            LibraryPage._clash_store(page, *args)
            write.assert_called_once_with("warning")
            write.reset_mock()
            LibraryPage._clash_store(page, args[0] - 1, *args[1:])
            write.assert_not_called()
