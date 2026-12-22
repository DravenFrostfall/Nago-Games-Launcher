"""Steam Display options and real wrapper subprocesses with a stand-in Proton."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from unittest.mock import patch

from nago_launcher import steam_options, steam_opti
from cases_dialog import DialogCase


class SteamOptiTests(DialogCase):
    def setUp(self):
        super().setUp()
        self.con.execute("UPDATE games SET game_type='steam', exe_path='123', steam_opts=?",
                         (json.dumps({"opti_dll": "auto"}),))
        self.con.commit()

    def test_existing_proton_becomes_managed_then_off(self):
        def enable(d):
            d._v2_go("display")
            self.app.processEvents()
            # Proton's copy was the choice: NAGO's takes over its name.
            self.assertEqual((d._opti_mode.current(), d._opti_dll_combo.currentData()),
                             (d._OPTI_ON, "dxgi.dll"))
            self.assertTrue(d._opti_patcher_cb.isEnabled())
            self.assertTrue(d._opti_ini_edit_btn.isEnabled())
            combo = d._opti_dll_combo
            combo.setCurrentIndex(combo.findData("asi:auto"))
            d._opti_patcher_cb.setChecked(True)
            line = d._st_output.toPlainText()
            self.assertIn('WINEDLLOVERRIDES="dinput8=n,b"', line)
            self.assertIn("steam_opti.py", line)
            self.assertNotIn("PROTON_USE_OPTISCALER", line)
            self.assertEqual(line.count("%command%"), 1)
        row = self.edit(enable)
        self.assertEqual(json.loads(row["steam_opts"])["opti_nago"], "asi:auto+optipatcher")
        self.assertFalse(row["optiscaler_dll"])

        def disable(d):
            self.assertTrue(d._opti_patcher_cb.isChecked())
            self.assertEqual(d._opti_dll_combo.currentData(), "asi:auto")
            d._opti_mode.button(d._OPTI_OFF).click()
            self.assertFalse(d._opti_patcher_cb.isEnabled())
            self.assertNotIn("steam_opti.py", d._st_output.toPlainText())
        self.assertFalse(json.loads(self.edit(disable)["steam_opts"])["opti_nago"])

    def test_old_proton_choice_keeps_its_name(self):
        for saved, want in ((dict(opti_dll="winmm.dll"), "winmm.dll"), (dict(opti_dll="auto"), "dxgi.dll"),
                            (dict(opti_dll="winmm.dll", opti_nago="dxgi.dll"), "dxgi.dll"), ({}, "")):
            options = steam_options.load_options(json.dumps(saved))[0]
            self.assertEqual(options["opti_nago"], want)
            self.assertNotIn("opti_dll", options)

    def fixture(self):
        self.home = self.root / "nago-launcher"
        self.home.mkdir()
        self.tools = self.home / "tools/optiscaler"
        for file in ("versions/v/OptiScaler.dll", "versions/v/OptiScaler.ini",
                     "optipatcher/p/OptiPatcher.asi", "asi-loader/a/dinput8.dll"):
            path = self.tools / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[Plugins]\nPath=auto\n")
        (self.home / "config.json").write_text(json.dumps(dict(
            optiscaler_version="v", optiscaler_optipatcher="p", optiscaler_asi_loader="a")))
        self.folder = self.root / "steamapps/common/Test Game"
        self.folder.mkdir(parents=True)
        (self.root / "steamapps/appmanifest_123.acf").write_text('"installdir" "Test Game"\n')
        self.image = self.folder / "game.exe"
        self.image.touch()
        self.proton = self.root / "proton"
        self.proton.write_text("""import json,os,sys
from pathlib import Path
assert sys.argv[-1] == "one argument"
d = Path(sys.argv[2]).parent
print(json.dumps([os.environ['WINEDLLOVERRIDES'],(d/'OptiScaler.asi').is_file(),
    (d/'OptiScaler/plugins/OptiPatcher.asi').is_file(),(d/'dinput8.dll').is_file()]))
if (d/'OptiScaler.asi').is_file():
    with (d/'OptiScaler.ini').open('a') as f: f.write('Edited=1\\n')
sys.exit(17)
""")
        self.options = dict(opti_nago="asi:auto+optipatcher", env="WINEDLLOVERRIDES=foo=b")
        self.con.execute("UPDATE games SET steam_opts=?", (json.dumps(self.options),))
        self.con.commit()
        shutil.copy2(self.root / "games.db", self.home / "games.db")

    def launch_wrapper(self, appid="123"):
        line = steam_options.build_line(self.options, lambda: [], game_id=1, appid="123")
        cmd = shlex.split(line)
        self.assertEqual(cmd.pop(), "%command%")
        env = dict(os.environ, XDG_DATA_HOME=str(self.root), SteamAppId=appid, WINEDLLOVERRIDES="foo=b")
        env["WINEDLLOVERRIDES"] = cmd.pop(0).split("=", 1)[1]
        env["PROTON_USE_OPTISCALER"] = "0"
        run = subprocess.run(cmd + [sys.executable, str(self.proton), "waitforexitandrun",
                                    str(self.image), "one argument"], env=env, capture_output=True,
                             text=True, timeout=15)
        self.assertEqual(run.returncode, 17, run.stderr)
        return json.loads(run.stdout.strip().splitlines()[-1])

    def test_wrapper_deploy_and_cleanup(self):
        self.fixture()
        self.assertEqual(self.launch_wrapper(), ["foo=b;dinput8=n,b", True, True, True])
        self.assertEqual(list(self.folder.iterdir()), [self.image])
        self.assertIn("Edited=1", (self.tools / "games/1/OptiScaler.ini").read_text())

    def test_skip_wrong_game_conflicts_and_symlinks(self):
        self.fixture()
        skip = ["foo=b", False, False, False]
        self.assertEqual(self.launch_wrapper("456"), skip)
        own = self.folder / "OPTISCALER.INI"
        own.write_text("user config")
        self.assertEqual(self.launch_wrapper(), skip)
        self.assertEqual(own.read_text(), "user config")
        own.unlink()
        (self.folder / "OptiScaler").symlink_to(self.root)
        self.assertEqual(self.launch_wrapper(), skip)
        self.assertFalse((self.root / "plugins").exists())

    def test_only_unique_steam_proton_targets(self):
        self.fixture()
        cmd = ["proton", "waitforexitandrun"]
        with patch.dict(os.environ, SteamAppId="123"):
            self.assertIsNone(steam_opti._target([str(self.image)], "123"))
            self.assertIsNone(steam_opti._target(cmd + [str(self.exe)], "123"))
            (self.folder / "Launcher.exe").touch()
            (self.folder / "PlayRDR2.exe").touch()
            self.assertIsNone(steam_opti._target(cmd + [str(self.folder / "PlayRDR2.exe")], "123"))
            self.assertIsNone(steam_opti._target(cmd + [str(self.folder / "Launcher.exe")], "123"))
            (self.folder / "Engine").mkdir()
            binary = self.folder / "Test/Binaries/Win64/test-Shipping.exe"
            binary.parent.mkdir(parents=True)
            binary.touch()
            self.assertEqual(steam_opti._target(cmd + [str(self.image)], "123")[0], binary)
            (binary.parent / "other-Shipping.exe").touch()
            self.assertIsNone(steam_opti._target(cmd + [str(self.image)], "123"))

    def test_pasted_line_cannot_nest_wrapper(self):
        opts = dict(opti_nago="dxgi.dll", env="A=1", args="-windowed")
        with patch.object(sys, "executable", "/path with spaces/python"):
            line = steam_options.build_line(opts, lambda: [], game_id=1, appid=123)
            self.assertEqual(steam_options.split_paste(line, "", in_env=True), ("A=1", "-windowed"))

    def test_live_wrapper_and_interrupted_run(self):
        self.fixture()
        state = self.tools / "deployed.json"
        record = {"dir": str(self.folder), "steam_pid": os.getpid(), "gen": 3,
                  "pfx": str(self.root / "compatdata/123"), "created": ["owned.dll"]}
        link = self.folder / "owned.dll"
        link.symlink_to(self.tools / "versions/v/OptiScaler.dll")
        state.write_text(json.dumps({"_gen": 3, "1": record}))
        self.assertEqual(self.launch_wrapper(), ["foo=b", False, False, False])
        self.assertTrue(link.exists())
        record["steam_pid"] = 99999999
        state.write_text(json.dumps({"_gen": 3, "1": record}))
        self.assertEqual(self.launch_wrapper(), ["foo=b;dinput8=n,b", True, True, True])
        self.assertFalse(link.is_symlink())
        self.assertEqual(json.loads(state.read_text()), {"_gen": 4})

    def test_plain_dll_and_replaced_ini(self):
        self.fixture()
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.home / "games.db")) as db, db:
            db.execute("UPDATE games SET steam_opts=?", (json.dumps(dict(opti_nago="dxgi.dll")),))
        self.proton.write_text("""import json,os,sys
from pathlib import Path
d = Path(sys.argv[2]).parent
assert (d/'dxgi.dll').is_symlink()
(d/'replacement').write_text('external change')
(d/'replacement').replace(d/'OptiScaler.ini')
print(json.dumps(os.environ['WINEDLLOVERRIDES']))
sys.exit(17)
""")
        self.assertEqual(self.launch_wrapper(), "foo=b;dxgi=n,b")
        self.assertFalse((self.folder / "dxgi.dll").is_symlink())
        self.assertEqual((self.folder / "OptiScaler.ini").read_text(), "external change")

    def test_merge_and_rebuild_launch_line(self):
        opts = dict(opti_nago="dxgi.dll", gamescope=True, mangohud=True,
                    env='WINEDLLOVERRIDES="dinput8,dsound,d3dcompiler_47=n,b"')
        line = steam_options.build_line(opts, lambda: [], game_id=1, appid=123)
        self.assertIn('WINEDLLOVERRIDES="dxgi,dinput8,dsound,d3dcompiler_47=n,b"', line)
        env, args = steam_options.split_paste(line, "", in_env=True)
        rebuilt = steam_options.build_line(dict(opts, env=env, args=args), lambda: [], game_id=1, appid=123)
        for token in ("gamescope", "mangohud", "steam_opti.py", "dxgi,", "WINEDLLOVERRIDES="):
            self.assertEqual(rebuilt.count(token), 1, rebuilt)
        self.assertEqual(steam_options.with_loader("dxgi=;foo=b", "dxgi"), ("dxgi=;foo=b", ""))
        proton = dict(opts, opti_nago="")
        pasted = steam_options.build_line(proton, lambda: [])
        env, args = steam_options.split_paste(pasted, "", in_env=True)
        self.assertEqual(steam_options.build_line(dict(proton, env=env, args=args), lambda: []).count("gamescope"), 1)
        opts.update(env="gamemoderun")
        line = steam_options.build_line(opts, lambda: [], game_id=1, appid=123)
        self.assertIn('WINEDLLOVERRIDES="dxgi=n,b" gamemoderun', line)

    def test_crash_offline_and_disabled_mode(self):
        import sqlite3
        from contextlib import closing
        self.fixture()
        crash = """import os,sys
from nago_launcher import optiscaler,steam_opti
optiscaler._apply_tweaks = lambda *a: os._exit(47)
steam_opti._prepare('1','123',['proton','waitforexitandrun',sys.argv[1]])
"""
        proc = subprocess.run([sys.executable, "-c", crash, str(self.image)],
                              env=dict(os.environ, XDG_DATA_HOME=str(self.root), SteamAppId="123"),
                              capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 47, proc.stderr)
        state = self.tools / "deployed.json"
        record = json.loads(state.read_text())["1"]
        self.assertIn("OptiScaler.asi", record["created"])
        self.assertTrue((self.folder / "dinput8.dll").is_symlink())
        with closing(sqlite3.connect(self.home / "games.db")) as db, db:
            db.execute("UPDATE games SET steam_opts='{}'")
        offline = self.folder.rename(self.root / "offline")
        self.assertEqual(self.launch_wrapper(), ["foo=b", False, False, False])
        self.assertEqual(json.loads(state.read_text())["1"], record)
        offline.rename(self.folder)
        loader = self.folder / "dinput8.dll"
        loader.unlink()
        loader.write_text("replacement")
        self.assertEqual(self.launch_wrapper(), ["foo=b", False, False, True])
        self.assertEqual(loader.read_text(), "replacement")
        self.assertNotIn("1", json.loads(state.read_text()))
        self.assertFalse((self.folder / "OptiScaler").exists())

    def test_case_variant_plugin(self):
        self.fixture()
        plugin = self.folder / "optiscaler/Plugins/OptiPatcher.asi"
        plugin.parent.mkdir(parents=True)
        plugin.write_text("existing")
        self.assertEqual(self.launch_wrapper(), ["foo=b", False, False, False])
        self.assertEqual(plugin.read_text(), "existing")

    def test_handoff_then_persistent_helper(self):
        from nago_launcher import optiscaler as opti
        self.fixture()
        state = {"1": dict(dir=str(self.folder), gen=2, steam_pid=99999999, pfx="prefix")}
        clock = [0]
        def activity(prefix):
            if clock[0] == 0:
                return "idle"
            return "busy" if clock[0] <= 20 else "helpers"
        with patch.object(opti, "_load_state", return_value=state), \
                patch.object(opti, "steam_activity", activity), \
                patch.object(opti.time, "monotonic", lambda: clock[0]), \
                patch.object(opti.time, "sleep", lambda n: clock.__setitem__(0, clock[0]+n)), \
                patch.object(opti, "_undeploy", side_effect=lambda *a, **k: state.clear()):
            self.assertTrue(opti.steam_cleanup("1", 2, background=True))
        self.assertEqual(clock[0], 55)

    def test_restore_keeps_wrapper_and_settings(self):
        from unittest.mock import Mock
        from nago_launcher import main_window, removal, db
        self.fixture()
        hid = removal.history_add(self.row(), remove=True)
        main_window.MainWindow._restore_from_history(Mock(library_page=self.page), hid)
        restored = db.db_get_game(2)
        self.assertEqual(restored["steam_opti_id"], 1)
        self.assertEqual(json.loads(restored["steam_opts"]), self.options)
        shutil.copy2(self.root / "games.db", self.home / "games.db")
        self.assertEqual(self.launch_wrapper(), ["foo=b;dinput8=n,b", True, True, True])

    def test_removing_from_history_drops_optiscaler_settings(self):
        from unittest.mock import Mock
        from nago_launcher import optiscaler, pages, removal, db
        self.fixture()
        for shared in (True, False):
            with self.subTest(shared=shared):
                with db.db_con() as con:
                    con.execute("DELETE FROM history")
                hid = removal.history_add(self.row())
                with db.db_con() as con:
                    if not shared:
                        con.execute("DELETE FROM games")
                    con.commit()
                page = Mock(_rows=removal.history_rows())
                box = self.replace(pages, "NAGOMessageBox").return_value
                box.result_label.return_value = "Remove"
                box.checkbox_checked.return_value = False
                forget = self.replace(optiscaler, "optiscaler_forget_game")
                pages.HistoryPage._remove(page, hid)
                self.assertEqual(removal.history_rows(), [])
                self.assertEqual(forget.called, not shared)

    def test_auto_uses_actual_free_loader(self):
        self.fixture()
        busy = self.folder / "dinput8.dll"
        busy.write_text("unrelated DLL")
        self.assertEqual(self.launch_wrapper(), ["foo=b;winmm=n,b", True, True, True])
        self.assertEqual(busy.read_text(), "unrelated DLL")
        self.assertFalse((self.folder / "winmm.dll").is_symlink())

    def test_activity_distinguishes_helpers_and_game(self):
        from nago_launcher import optiscaler as opti
        prefix = str(self.root / "compatdata/123")
        cmd = self.root / "cmdline"
        with patch.object(opti, "iter_wine_prefixes", return_value=[(self.root, prefix)]):
            cmd.write_bytes(b"wine64\0C:\\windows\\system32\\services.exe\0")
            self.assertEqual(opti.steam_activity(prefix + "/pfx"), "helpers")
            cmd.write_bytes(b"C:\\Games\\RDR2.exe\0")
            self.assertEqual(opti.steam_activity(prefix), "busy")
            self.assertEqual(opti.steam_activity(prefix + "0"), "idle")
