"""Importing games from store launchers installed as Utilities (launcher_import.py)."""
import json
import os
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

    def test_import_to_umu_keeps_store_game_entry_points(self):
        """A store Utility supplies the prefix and runner, never an extra command."""
        from unittest.mock import Mock, patch
        from nago_launcher import launch_build, runners

        # EA and Battle.net use the generic uninstall registry fallback.
        # Give each a small registered starter and a larger competing exe.
        with (self.pfx / "system.reg").open("a") as reg:
            for title in ("EA Fixture", "Battle Fixture"):
                folder = self.pfx / "drive_c" / "Games" / title
                folder.mkdir(parents=True)
                (folder / "Start.exe").touch()
                (folder / "Other.exe").write_bytes(b"larger")
                reg.write(f'\n[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Uninstall\\\\{title}]\n'
                          f'"DisplayName"="{title}"\n'
                          f'"InstallLocation"="C:\\\\Games\\\\{title}"\n'
                          f'"DisplayIcon"="C:\\\\Games\\\\{title}\\\\Start.exe,0"\n')

        cases = [
            (ROCKSTAR_EXE, "Red Dead Redemption 2", "RDR2.exe"),
            (ROCKSTAR_EXE, "Grand Theft Auto V", "PlayGTAV.exe"),
            (UBISOFT_EXE, "Far Cry 5", "FarCry5.exe"),
            ("drive_c/GOG Galaxy/GalaxyClient.exe", "The Witcher 3: Wild Hunt", "witcher3.exe"),
            ("drive_c/EA Desktop/EADesktop.exe", "EA Fixture", "Start.exe"),
            ("drive_c/Battle.net/Battle.net.exe", "Battle Fixture", "Start.exe"),
        ]
        host = Mock(config={})
        host._prefix_peers_running.return_value = []
        prep = dict(gamescope_active=False)
        with (patch.dict(os.environ, {"HOME": str(self.pfx.parent), "PATH": "",
                                      "STORE": "ea", "GAMEID": "umu-999"}, clear=True),
              patch.object(runners, "find_umu_run", return_value="/umu-run"),
              patch.object(launch_build, "_per_game_shader_cache_on", return_value=False),
              patch.object(launch_build, "_umu_since", return_value=None)):
            for utility, title, expected in cases:
                with self.subTest(title=title):
                    entry = self.games(utility)[title]
                    game = dict(entry, id=100, prefix_path=entry["utility_prefix"],
                                proton_path=entry["utility_proton"], launch_args='--test "two words"')
                    plan = launch_build.new_plan(host, game, prep)
                    launch_build.fill_plan(host, plan)
                    self.assertEqual(Path(entry["exe_path"]).name, expected)
                    self.assertEqual(plan.cmd, ["/umu-run", entry["exe_path"], "--test", "two words"])
                    self.assertEqual(plan.env["WINEPREFIX"], str(self.pfx))
                    self.assertEqual(plan.env["PROTONPATH"], "GE-Proton10")
                    for key in ("STORE", "GAMEID", "PROTON_VERB"):
                        self.assertNotIn(key, plan.env)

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

    def _game(self, exes, primary, tasks=()):
        """A GOG install of {path: size} whose manifest starts `primary`."""
        folder = self.pfx / "drive_c/GOG Games" / Path(primary).stem
        for rel, size in exes.items():
            p = folder / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\0" * size)
        play = [{"type": "FileTask", "category": "game", "isPrimary": True, "path": primary}]
        play += [{"type": "FileTask", "category": c, "path": p} for c, p in tasks]
        (folder / "goggame-1.info").write_text(json.dumps(
            {"gameId": "1", "rootGameId": "1", "name": "G", "playTasks": play}))
        exe = li.pick_game_exe(str(folder), "", str(self.pfx))
        return str(Path(exe).relative_to(folder))

    def test_the_game_is_picked_not_its_own_launcher(self):
        # Baldur's Gate 3: Vulkan is its launcher's default, even if DX11 is bigger.
        self.assertEqual(self._game({"Launcher/LariLauncher.exe": 50, "bin/bg3.exe": 900,
                                     "bin/bg3_dx11.exe": 950}, "Launcher\\LariLauncher.exe"),
                         "bin/bg3.exe")
        self.assertEqual(self._game({"REDprelauncher.exe": 50, "bin/x64/witcher3.exe": 950,
                                     "bin/x64_dx12/witcher3.exe": 900}, "REDprelauncher.exe"),
                         "bin/x64_dx12/witcher3.exe")
        self.assertEqual(self._game({"SkyrimSELauncher.exe": 50, "SkyrimSE.exe": 900,
                                     "unins000.exe": 990}, "SkyrimSELauncher.exe"),
                         "SkyrimSE.exe")

    def test_manifest_game_entry_beats_the_biggest_exe(self):
        self.assertEqual(self._game({"FooLauncher.exe": 50, "Foo.exe": 10, "Editor.exe": 900},
                                    "FooLauncher.exe", [("tool", "Editor.exe"), ("game", "Foo.exe")]),
                         "Foo.exe")

    def test_launcher_stays_when_no_game_is_found(self):
        self.assertEqual(self._game({"BarLauncher.exe": 50, "config.exe": 10}, "BarLauncher.exe"),
                         "BarLauncher.exe")

    def test_registered_launcher_is_reported_for_older_imports(self):
        folder = self.pfx / "drive_c/GOG Games/Witcher 3"
        (folder / "REDprelauncher.exe").write_bytes(b"x")
        reg = self.pfx / "system.reg"
        reg.write_text(reg.read_text().replace("bin\\\\x64\\\\witcher3.exe", "REDprelauncher.exe"))
        game = self.games()["The Witcher 3: Wild Hunt"]
        self.assertTrue(game["exe_path"].endswith("bin/x64/witcher3.exe"))
        self.assertEqual(game["registered_exe"], str(folder / "REDprelauncher.exe"))

    def test_no_exe_is_reported_not_guessed(self):
        for exe in (self.pfx / "drive_c/Program Files/Rockstar Games/Red Dead Redemption 2").glob("*.exe"):
            exe.unlink()
        rdr2 = self.games()["Red Dead Redemption 2"]
        self.assertEqual(rdr2["exe_path"], "")
        self.assertEqual(rdr2["source"], "exe not found")


if __name__ == "__main__":
    unittest.main()
