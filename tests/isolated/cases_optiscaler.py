"""OptiScaler deployment into a game folder: files, run-only ini values, cleanup."""
from pathlib import Path, PureWindowsPath
import shutil
import tempfile

from nago_launcher import optiscaler
from profile_case import ProfileCase

_INI = """[Plugins]
Path=auto
LoadAsiPlugins=auto

[Log]
LogToFile=auto
LogLevel=auto
LogFileName=auto
"""


def _unix(wine_path: str) -> Path:
    """Z:\\a\\b -> /a/b, the way Wine maps its Z: drive."""
    p = PureWindowsPath(wine_path)
    assert p.drive.upper() == "Z:", wine_path
    return Path("/", *p.parts[1:])


class OptiScalerDeployTests(ProfileCase):
    def setUp(self):
        super().setUp()
        # Inside NAGO's OptiScaler folder: cleanup only removes links into it.
        optiscaler.OPTISCALER_HOME.mkdir(parents=True, exist_ok=True)
        tools = Path(tempfile.mkdtemp(dir=optiscaler.OPTISCALER_HOME))
        self.addCleanup(shutil.rmtree, tools, True)
        release = tools / "release"
        release.mkdir()
        (release / "OptiScaler.dll").write_bytes(b"dll")
        (release / "OptiScaler.ini").write_text(_INI)
        loader = tools / "asi" / "dinput8.dll"
        patcher = tools / "patcher" / "OptiPatcher.asi"
        for f in (loader, patcher):
            f.parent.mkdir()
            f.write_bytes(b"x")
        self.game_dir = self.root / "Red Dead Redemption 2"
        self.game_dir.mkdir()
        self.replace(optiscaler, "optiscaler_installed_dir", return_value=release)
        self.replace(optiscaler, "asi_loader_file", return_value=loader)
        self.replace(optiscaler, "optipatcher_file", return_value=patcher)
        self.replace(optiscaler, "optiscaler_target_dir", return_value=self.game_dir)
        self.game = {"id": 252, "game_type": "proton"}

    def deploy(self, setting):
        result = optiscaler.optiscaler_deploy(self.game, setting, str(self.root / "pfx"))
        self.assertIsNotNone(result)
        self.addCleanup(optiscaler._undeploy, "252")
        return optiscaler._read_ini(self.game_dir / "OptiScaler.ini")

    def test_optipatcher_folder_is_the_one_optiscaler_scans(self):
        # OptiScaler 0.9.5 ignores its ini comment's ".\\OptiScaler\\plugins\\"
        # and scans <its folder>\\plugins unless [Plugins] Path says otherwise.
        for setting in ("asi:auto+optipatcher", "winmm.dll+optipatcher"):
            with self.subTest(setting=setting):
                ini = self.deploy(setting)
                self.assertEqual(optiscaler._ini_get(ini, "Plugins", "LoadAsiPlugins"), "true")
                scanned = _unix(optiscaler._ini_get(ini, "Plugins", "Path"))
                self.assertTrue((scanned / "OptiPatcher.asi").is_file())
                # Kept out of folders an ASI loader scans itself, so it can't load twice.
                self.assertNotIn(scanned, {self.game_dir, self.game_dir / "plugins",
                                           self.game_dir / "scripts"})
                optiscaler._undeploy("252")

    def test_path_left_alone_without_optipatcher(self):
        ini = self.deploy("asi:auto")
        self.assertEqual(optiscaler._ini_get(ini, "Plugins", "Path"), "auto")
        self.assertEqual(optiscaler._ini_get(ini, "Plugins", "LoadAsiPlugins"), "auto")

    def test_run_only_path_is_not_saved_into_the_games_ini(self):
        self.deploy("asi:auto+optipatcher")
        optiscaler._undeploy("252")
        saved = optiscaler._read_ini(optiscaler.optiscaler_game_ini("252"))
        self.assertEqual(optiscaler._ini_get(saved, "Plugins", "Path"), "auto")
        self.assertFalse((self.game_dir / "OptiScaler").exists())
