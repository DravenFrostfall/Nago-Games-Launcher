"""Importing games from store launchers installed as Utilities (launcher_import.py)."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "isolated"))
from launcher_fixture import ROCKSTAR_EXE, UBISOFT_EXE, make_launcher_prefix  # noqa: E402

from nago_launcher import launcher_import as li  # noqa: E402


class LauncherImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pfx = make_launcher_prefix(Path(tmp.name) / "Rockstar@3")

    def games(self, own=ROCKSTAR_EXE):
        util = {"id": 3, "prefix": str(self.pfx), "exe_path": str(self.pfx / own),
                "proton_path": "GE-Proton10"}
        return {g["name"]: g for g in li.find_launcher_games(util)}

    def rel(self, game):
        return str(Path(game["exe_path"]).relative_to(self.pfx / "drive_c"))

    def test_kind_from_the_utility_exe(self):
        self.assertEqual(li.launcher_kind("/p/drive_c/Program Files/Rockstar Games/Launcher/"
                                          "Launcher.exe"), "rockstar")
        self.assertEqual(li.launcher_kind("/p/Some Game/Launcher.exe"), "")
        self.assertEqual(li.launcher_kind("C:\\Ubisoft\\upc.exe"), "ubisoft")
        self.assertEqual(li.launcher_kind("/g/GOG Galaxy/GalaxyClient.exe"), "gog")
        self.assertEqual(li.launcher_kind("/e/EA Desktop/EADesktop.exe"), "ea")
        self.assertEqual(li.launcher_kind("/b/Battle.net/Battle.net.exe"), "battlenet")
        # Epic games need the launcher's login tokens: not offered.
        self.assertEqual(li.launcher_kind("/e/EpicGamesLauncher.exe"), "")

    def test_games_names_and_exes(self):
        g = self.games()
        self.assertEqual(sorted(g), ["Assassin's Creed Origins", "Far Cry 5", "Grand Theft Auto V",
                                     "Red Dead Redemption 2", "The Witcher 3: Wild Hunt"])
        self.assertEqual(self.rel(g["Red Dead Redemption 2"]),
                         "Program Files/Rockstar Games/Red Dead Redemption 2/RDR2.exe")
        # GTA V starts through PlayGTAV.exe, not the bigger GTA5.exe.
        self.assertTrue(self.rel(g["Grand Theft Auto V"]).endswith("PlayGTAV.exe"))
        # A bigger crash reporter never beats the game.
        self.assertTrue(self.rel(g["Far Cry 5"]).endswith("bin/FarCry5.exe"))
        # Ubisoft's install key gives the folder; the uninstall entry the name.
        self.assertTrue(self.rel(g["Assassin's Creed Origins"]).endswith("ACOrigins.exe"))

    def test_types_and_borrowed_prefix(self):
        g = self.games()
        self.assertEqual(g["The Witcher 3: Wild Hunt"]["game_type"], "gog")
        self.assertEqual(g["Red Dead Redemption 2"]["game_type"], "proton")
        for game in g.values():
            self.assertEqual(game["utility_prefix"], str(self.pfx))
            self.assertEqual(game["utility_proton"], "GE-Proton10")
            self.assertEqual(game["utility_id"], 3)

    def test_launcher_parts_redists_and_dlc_are_not_games(self):
        names = " ".join(self.games(UBISOFT_EXE)).lower()
        for part in ("social club", "ubisoft connect", "visual c++", "dlc", "launcher"):
            self.assertNotIn(part, names)

    def test_missing_folder_and_unreadable_registry(self):
        reg = self.pfx / "system.reg"
        reg.write_text(reg.read_text().replace("Red Dead Redemption 2\"", "Gone\""))
        self.assertNotIn("Red Dead Redemption 2", self.games())
        reg.unlink()
        self.assertEqual(self.games(), {})

    def test_no_exe_is_reported_not_guessed(self):
        for exe in (self.pfx / "drive_c/Program Files/Rockstar Games/Red Dead Redemption 2").glob("*.exe"):
            exe.unlink()
        rdr2 = self.games()["Red Dead Redemption 2"]
        self.assertEqual(rdr2["exe_path"], "")
        self.assertEqual(rdr2["source"], "exe not found")


if __name__ == "__main__":
    unittest.main()
