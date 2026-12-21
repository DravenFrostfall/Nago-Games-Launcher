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

    def test_existing_proton_to_managed_and_back(self):
        def enable(d):
            d._v2_go("display")
            self.app.processEvents()
            self.assertEqual(d._opti_mode.current(), d._OPTI_PROTON)
            line = d._st_output.toPlainText()
            self.assertIn("PROTON_USE_OPTISCALER=1", line)
            self.assertNotIn("PROTON_OPTISCALER_NAME", line)
            d._opti_mode.button(d._OPTI_NAGO).click()
            self.assertTrue(d._opti_patcher_cb.isEnabled())
            self.assertTrue(d._opti_ini_edit_btn.isEnabled())
            combo = d._opti_dll_combo
            combo.setCurrentIndex(combo.findData("asi:auto"))
            d._opti_patcher_cb.setChecked(True)
            line = d._st_output.toPlainText()
            self.assertIn("steam_opti.py", line)
            self.assertNotIn("PROTON_USE_OPTISCALER", line)
            self.assertEqual(line.count("%command%"), 1)
        row = self.edit(enable)
        self.assertEqual(json.loads(row["steam_opts"])["opti_nago"], "asi:auto+optipatcher")
        self.assertFalse(row["optiscaler_dll"])

        def disable(d):
            self.assertTrue(d._opti_patcher_cb.isChecked())
            self.assertEqual(d._opti_dll_combo.currentData(), "asi:auto")
            d._opti_mode.button(d._OPTI_PROTON).click()
            self.assertFalse(d._opti_patcher_cb.isEnabled())
            self.assertNotIn("steam_opti.py", d._st_output.toPlainText())
            d._opti_mode.button(d._OPTI_OFF).click()
            self.assertNotIn("OPTISCALER", d._st_output.toPlainText())
        self.assertFalse(json.loads(self.edit(disable)["steam_opts"])["opti_nago"])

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
        self.options = dict(opti_nago="asi:auto+optipatcher")
        self.con.execute("UPDATE games SET steam_opts=?", (json.dumps(self.options),))
        self.con.commit()
        shutil.copy2(self.root / "games.db", self.home / "games.db")

    def launch_wrapper(self, appid="123"):
        line = steam_options.build_line(self.options, lambda: [], game_id=1, appid="123")
        cmd = shlex.split(line)
        self.assertEqual(cmd.pop(), "%command%")
        env = dict(os.environ, XDG_DATA_HOME=str(self.root), SteamAppId=appid, WINEDLLOVERRIDES="foo=b")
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
