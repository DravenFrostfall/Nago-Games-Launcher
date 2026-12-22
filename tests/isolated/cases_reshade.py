"""ReShade: download, game folder links, OptiScaler and Steam, Edit Game row."""
import hashlib
import io
import json
import shutil
import struct
from unittest.mock import Mock, patch
import zipfile

from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QLabel, QScrollArea

from nago_launcher import (
    config as profile, launch_build, optiscaler, reshade, steam_options,
)
from nago_launcher import tooltips as tips
from nago_launcher.game_dialog import GameDialog
from nago_launcher.game_editor import edit, reshade as row
from nago_launcher.game_editor.graphics import _DX_RULES
from nago_launcher.launch_options import parse_env_vars
from nago_launcher.prefix import parse_dll_overrides
from nago_launcher.widgets_base import _ElideLabel
from cases_dialog import DialogCase
import cases_steam_opti         # the module: importing the class would run its tests here too
from profile_case import ProfileCase

VERSION = "6.7.3"


def program(bits=64, imports=()):
    """A minimal Windows exe: headers, one section, an import table."""
    opt = struct.pack("<H", 0x20B if bits == 64 else 0x10B).ljust(112 if bits == 64 else 96, b"\0")
    opt += struct.pack("<4I", 0, 0, 0x1000, 40)
    table, names = b"", b""
    for name in imports:
        at = 0x1000 + 20 * (len(imports) + 1) + len(names)
        table += struct.pack("<5I", 0, 0, 0, at, 0)
        names += name.encode() + b"\0"
    data = table + bytes(20) + names
    head = b"MZ".ljust(0x3C, b"\0") + struct.pack("<I", 0x40)
    head += b"PE\0\0" + struct.pack("<HH12xHH", 0, 1, len(opt), 0) + opt
    head += b".rdata\0\0" + struct.pack("<4I16x", len(data), 0x1000, len(data), 0x400)
    return head.ljust(0x400, b"\0") + data


def install(version=VERSION):
    """What the Install button leaves behind."""
    for edition in reshade.EDITIONS:
        folder = reshade._VERSIONS / version / edition
        folder.mkdir(parents=True, exist_ok=True)
        for dll in reshade._DLLS:
            (folder / dll).write_bytes(b"MZ")
    reshade._COMPILER.mkdir(parents=True, exist_ok=True)
    for bits in (32, 64):
        reshade._compiler_file(bits).write_bytes(b"MZ")
    profile.merge_save_config({"reshade_version": version})


class ReShadeCase(ProfileCase):
    def setUp(self):
        super().setUp()
        for home in (reshade.RESHADE_HOME, optiscaler.OPTISCALER_HOME):
            self.addCleanup(shutil.rmtree, home, True)
        self.log = []
        self.replace(reshade._NAGOLog, "launch", side_effect=self.log.append)


class DownloadTests(ReShadeCase):
    def setup_exe(self, marker):
        pack = io.BytesIO()
        with zipfile.ZipFile(pack, "w") as z:
            for name in reshade._DLLS:
                z.writestr(name, b"MZ" + marker + name.encode())
        # Program code first (with a stray zip signature), a signature after.
        return (b"MZ" + b"PK\x03\x04").ljust(1024, b"\1") + pack.getvalue() + bytes(5000)

    def serve(self, missing=()):
        pack = io.BytesIO()
        with zipfile.ZipFile(pack, "w") as z:
            for name in ("r-main/Shaders/A.fx", "r-main/Textures/a.png", "r-main/README.md",
                         "r-main/../../evil.fx"):
                z.writestr(name, b"x")
        from requests import HTTPError
        self.asked = []

        def get(url, **_kw):
            self.asked.append(url)
            reply = Mock(headers={}, status_code=200)
            reply.__enter__ = lambda r: r
            reply.__exit__ = lambda *a: None
            if url == reshade._TAGS_API:
                reply.json.return_value = [{"name": n} for n in
                                           ("v6.7.3", "v6.10.0", "v6.7.4", "beta")]
            elif any(m in url for m in missing):
                reply.raise_for_status.side_effect = HTTPError(response=Mock(status_code=404))
            data = (self.setup_exe(b"addon" if "_Addon" in url else b"plain")
                    if url.endswith(".exe") else b"MZ" if url.endswith(".dll") else pack.getvalue())
            reply.iter_content.return_value = [data]
            return reply
        self.replace(reshade, "_requests", return_value=Mock(get=get))
        digest = hashlib.sha256(b"MZ").hexdigest()
        self.replace(reshade, "_COMPILERS",
                     {b: (n, digest) for b, (n, _d) in reshade._COMPILERS.items()})

    def run_worker(self):
        worker, done, failed = reshade.ReShadeInstallWorker(), [], []
        worker.finished_ok.connect(done.append)
        worker.failed.connect(failed.append)
        worker.run()
        return done, failed

    def test_install_gets_both_editions_compiler_and_effects(self):
        self.serve()
        self.assertEqual(self.run_worker(), (["6.10.0"], []))     # 6.10 is newer than 6.7
        self.assertEqual(reshade.get_reshade_version(), "6.10.0")
        home = reshade._VERSIONS / "6.10.0"
        self.assertEqual((home / "addon/ReShade64.dll").read_bytes(), b"MZaddonReShade64.dll")
        self.assertEqual((home / "standard/ReShade32.dll").read_bytes(), b"MZplainReShade32.dll")
        for name, _url in reshade._PACKS:
            files = {str(p.relative_to(reshade.EFFECTS_DIR / name))
                     for p in (reshade.EFFECTS_DIR / name).rglob("*") if p.is_file()}
            self.assertEqual(files, {"Shaders/A.fx", "Textures/a.png"})
        self.assertFalse(list(reshade.RESHADE_HOME.rglob(".new-*")))
        self.assertFalse(list(self.root.rglob("evil.fx")))

    def test_a_tag_without_files_yet_falls_back_one_version(self):
        self.serve(missing=("6.10.0",))
        self.assertEqual(self.run_worker()[0], ["6.7.4"])

    def test_failure_keeps_the_installed_version(self):
        install()
        self.serve(missing=(".exe",))
        done, failed = self.run_worker()
        self.assertFalse(done)
        self.assertIn("reshade.me", failed[0])
        self.assertEqual(reshade.get_reshade_version(), VERSION)

    def test_update_keeps_the_users_effects_and_a_version_in_use(self):
        install()
        mine = reshade.EFFECTS_DIR / "Mine" / "Glow.fx"
        mine.parent.mkdir(parents=True)
        mine.write_text("mine")
        install("6.0.0")
        profile.merge_save_config({"reshade_version": VERSION})
        optiscaler._save_state({"9": {"extras": [str(reshade._VERSIONS / VERSION)]}})
        self.serve()
        self.assertFalse(self.run_worker()[1])
        self.assertEqual(mine.read_text(), "mine")
        self.assertEqual({p.name for p in reshade._VERSIONS.iterdir()}, {"6.10.0", VERSION})

    def test_changed_compiler_is_refused(self):
        self.serve()
        self.replace(reshade, "_COMPILERS", {64: ("d3dcompiler_47.dll", "0" * 64)})
        self.assertIn("checksum", self.run_worker()[1][0])


class DeployTests(ReShadeCase):
    def setUp(self):
        super().setUp()
        install()
        self.folder = self.root / "Game, the"
        self.folder.mkdir()
        self.exe = self.folder / "game.exe"
        self.exe.write_bytes(program(imports=("KERNEL32.dll", "d3d9.dll", "d3d11.dll")))
        self.game = {"id": 7, "game_type": "proton", "exe_path": str(self.exe)}

    def deploy(self, setting="standard:auto", **kw):
        return reshade.reshade_deploy(self.game, setting, str(self.root / "pfx"), **kw)

    def names(self):
        return {p.name for p in self.folder.iterdir()}

    def test_link_and_cleanup_leave_the_game_folder_as_it_was(self):
        result = self.deploy("addon:auto")
        self.assertEqual(result["overrides"], ["dxgi", "d3dcompiler_47"])
        self.assertEqual((self.folder / "dxgi.dll").resolve(),
                         reshade._VERSIONS / VERSION / "addon/ReShade64.dll")
        base = reshade.reshade_game_dir(7)
        self.assertEqual(result["env"], {"RESHADE_BASE_PATH_OVERRIDE":
                                         "Z:" + str(base).replace("/", "\\")})
        ini = (base / "ReShade.ini").read_text()
        # ReShade splits lists on single commas.
        self.assertIn("AddonPath=Z:" + str(self.folder).replace("/", "\\").replace(",", ",,"), ini)
        self.assertIn("\\effects\\**\n", ini)
        (base / "ReShade.log").write_text("loaded")
        optiscaler._undeploy("7")
        self.assertEqual(self.names(), {"game.exe"})
        self.assertIn("it loaded this run", self.log[-1])
        self.assertTrue((base / "ReShade.ini").is_file())

    def test_not_loading_is_reported(self):
        self.deploy()
        optiscaler._undeploy("7")
        self.assertIn("did NOT load this run as dxgi.dll", self.log[-1])

    def test_menu_settings_survive_and_only_a_dead_addon_path_changes(self):
        self.deploy()
        optiscaler._undeploy("7")
        ini = reshade.reshade_game_dir(7) / "ReShade.ini"
        ini.write_text(ini.read_text() + "[INPUT]\nKeyOverlay=113,0,0,0\n")
        self.deploy()
        optiscaler._undeploy("7")
        before = ini.read_text()
        self.assertIn("KeyOverlay=113", before)
        moved = self.root / "Moved"
        self.folder.rename(moved)
        self.folder, self.game["exe_path"] = moved, str(moved / "game.exe")
        self.deploy()
        optiscaler._undeploy("7")
        self.assertIn("Moved", ini.read_text())
        self.assertIn("KeyOverlay=113", ini.read_text())

    def test_auto_name_and_bits(self):
        seen = lambda apis: dict(dx_key=_DX_RULES + ":x", dx_last=apis)
        for bits, imports, info, dll in (
                (32, ("d3d9.dll",), {}, "d3d9.dll"),
                (64, ("OPENGL32.dll",), {}, "opengl32.dll"),
                (64, (), {}, "dxgi.dll"),
                (64, ("d3d9.dll",), seen("dx12"), "dxgi.dll"),
                (32, (), seen("dx9"), "d3d9.dll"),
                (32, ("d3d9.dll", "d3d11.dll"), seen("dx9"), "d3d9.dll"),
                # The exe always loads this one, also after a switch to DirectX 11.
                (32, ("d3d11.dll",), seen("dx9"), "dxgi.dll"),
                # Last time's API may have been changed since: never a reason to stay out.
                (64, (), seen("vk"), "dxgi.dll"),
                (32, ("d3d9.dll",), seen("dx8"), "d3d9.dll")):
            with self.subTest(bits=bits, imports=imports, info=info):
                self.exe.write_bytes(program(bits, imports))
                plan = reshade.reshade_plan(dict(self.game, **info), "standard:auto")
                self.assertEqual((plan["dll"], plan["bits"]), (dll, bits))
                self.assertEqual(plan["blocker"], "")
        for imports, last, other in (({"d3d11.dll"}, "dx12", "d3d11.dll"), (set(), "dx12", "d3d12.dll"),
                                     ({"d3d11.dll", "d3d12.dll"}, "dx12", "d3d12.dll"),
                                     ({"d3d11.dll", "d3d12.dll"}, "", ""), (set(), "", "")):
            self.assertEqual(reshade._other_name(seen(last), imports), other)
        self.exe.write_bytes(b"not a program")
        self.assertEqual(reshade.reshade_plan(self.game, "standard:auto")["bits"], 64)
        self.exe.write_bytes(program(32))
        self.deploy("standard:d3d9.dll")
        self.assertEqual((self.folder / "d3d9.dll").resolve().name, "ReShade32.dll")
        self.assertEqual((self.folder / "d3dcompiler_47.dll").resolve().name, "d3dcompiler_47_32.dll")

    def test_the_games_own_files_stay(self):
        own = self.folder / "DXGI.dll"         # Wine ignores upper and lower case
        own.write_text("mod")
        compiler = self.folder / "D3DCompiler_47.dll"
        compiler.write_text("game")
        # Named as it is on disk. Imports d3d11: Auto uses that, a fixed pick stays.
        self.assertIsNone(self.deploy("standard:dxgi.dll"))
        self.assertIn("the game folder already has DXGI.dll", self.log[-1])
        self.assertEqual(self.names(), {"game.exe", own.name, compiler.name})
        self.assertEqual(self.deploy()["overrides"][0], "d3d11")
        self.assertNotIn("d3dcompiler_47.dll", self.names())
        optiscaler._undeploy("7")
        self.assertEqual((own.read_text(), compiler.read_text()), ("mod", "game"))

    def test_crash_and_failed_link_leave_nothing(self):
        self.deploy()
        with patch.object(optiscaler, "_prefix_busy", return_value=0):
            self.assertIsNotNone(self.deploy("standard:d3d9.dll"))     # a run NAGO never saw end
        self.assertNotIn("dxgi.dll", self.names())
        optiscaler._undeploy("7")
        with patch.object(reshade.os, "symlink", side_effect=OSError(1, "not permitted")):
            self.assertIsNone(self.deploy())
        self.assertEqual(self.names(), {"game.exe"})
        self.assertNotIn("7", optiscaler._load_state())

    def versioned(self, name, product):
        """A Windows file that says what it is, as real ones do."""
        path = self.folder / name
        path.write_bytes(b"MZ" + f"ProductName\0\0{product}\0".encode("utf-16-le"))
        return path

    def plan(self, setting="standard:auto", **kw):
        return reshade.reshade_plan(self.game, setting, **kw)

    def test_the_file_in_the_way_is_named(self):
        own = self.versioned("DXGI.dll", "DXVK")
        self.assertEqual(self.plan("standard:dxgi.dll")["blocker"],
                         "the game folder already has DXGI.dll (DXVK)")
        self.assertEqual((self.plan()["dll"], self.plan()["blocker"]), ("d3d11.dll", ""))
        self.assertIn("DXGI.dll (DXVK)", optiscaler.optiscaler_blocker(self.game, "dxgi.dll"))
        own.unlink()
        # A second ReShade never goes in, whatever its name.
        for file in ("dxgi.dll", "dinput8.dll"):
            own = self.versioned(file, "ReShade")
            self.assertEqual(self.plan("standard:d3d11.dll")["own"], "")    # only a label
            own.write_bytes(own.read_bytes() + b"ReShadeVersion\0")
            for setting in ("standard:auto", "standard:d3d11.dll"):
                self.assertEqual(self.plan(setting)["blocker"], f"the game already has ReShade ({file})")
            own.write_bytes(own.read_bytes() + "ProductVersion\0006.9.1\0".encode("utf-16-le")
                            + b"ReShadeRegisterAddon\0")
            self.assertEqual(self.plan()["own"], f"ReShade 6.9.1 with add-on support ({file})")
            own.write_bytes(own.read_bytes() + b"has only limited add-on functionality.")
            self.assertEqual(self.plan()["own"], f"ReShade 6.9.1 ({file})")
            own.unlink()
        # Next to an OptiScaler of the user's, Auto doesn't pick another name.
        self.versioned("dxgi.dll", "OptiScaler")
        self.assertIn("dxgi.dll (OptiScaler)", self.plan()["blocker"])

    def test_protons_optiscaler_keeps_its_name(self):
        self.assertIn("Proton's OptiScaler uses dxgi.dll", self.plan(proton_opti="dxgi.dll")["blocker"])
        self.assertEqual(self.plan(proton_opti="winmm.dll")["blocker"], "")
        self.assertIsNone(self.deploy(proton_opti="dxgi.dll"))
        self.assertEqual(self.names(), {"game.exe"})

    def test_two_entries_sharing_a_folder(self):
        first = self.deploy()
        with patch.object(optiscaler, "_prefix_busy", return_value=1):
            self.game["id"] = 8
            self.assertIsNone(self.deploy())        # the first one still runs
        self.assertIsNotNone(self.deploy())
        running = self.names()
        optiscaler._undeploy("7", generation=first["gen"])
        self.assertEqual(self.names(), running)
        optiscaler._undeploy("8")
        self.assertEqual(self.names(), {"game.exe"})

    def test_a_users_optiscaler_log_stays(self):
        self.deploy()
        (self.folder / "OptiScaler.log").write_text("theirs")
        optiscaler._undeploy("7")
        self.assertEqual(self.names(), {"game.exe", "OptiScaler.log"})

    def test_failing_next_to_optiscaler_leaves_only_optiscaler(self):
        gen = self.with_optiscaler()["gen"]
        before, ini = self.names(), (self.folder / "OptiScaler.ini").read_text()
        real = reshade.os.symlink

        def link(src, dest):
            if str(dest).endswith("d3dcompiler_47.dll"):
                raise OSError(5, "I/O error")
            real(src, dest)
        with patch.object(reshade.os, "symlink", side_effect=link):
            self.assertIsNone(self.deploy(opti_gen=gen))
        self.assertEqual(self.names(), before)
        self.assertEqual((self.folder / "OptiScaler.ini").read_text(), ini)
        optiscaler._undeploy("7")
        self.assertEqual(self.names(), {"game.exe"})

    def test_start_and_close_again_and_again_with_optipatcher(self):
        patcher = optiscaler.OPTISCALER_HOME / "optipatcher/p/OptiPatcher.asi"
        loader = optiscaler.OPTISCALER_HOME / "asi-loader/a/dinput8.dll"
        for file in (patcher, loader):
            file.parent.mkdir(parents=True)
            file.write_bytes(b"MZ")
        self.replace(optiscaler, "optipatcher_file", return_value=patcher)
        self.replace(optiscaler, "asi_loader_file", return_value=loader)
        self.with_optiscaler()
        optiscaler._undeploy("7")
        for setting, name in (("dxgi.dll+optipatcher", "dxgi.dll"),
                              ("asi:auto+optipatcher", "OptiScaler.asi")) * 2:
            with self.subTest(setting=setting):
                gen = optiscaler.optiscaler_deploy(self.game, setting, "")["gen"]
                self.assertIsNotNone(self.deploy("addon:auto", opti_gen=gen))
                self.assertLessEqual({name, "ReShade64.dll", "OptiScaler.ini"}, self.names())
                self.assertTrue((self.folder / "OptiScaler/plugins/OptiPatcher.asi").is_file())
                self.assertIn("LoadReshade=true", (self.folder / "OptiScaler.ini").read_text())
                optiscaler._undeploy("7", generation=gen)
                self.assertEqual(self.names(), {"game.exe"})

    def test_addon_folder_follows_the_game_but_not_a_users_pick(self):
        self.deploy("addon:auto")
        optiscaler._undeploy("7")
        ini = reshade.reshade_game_dir(7) / "ReShade.ini"
        other = self.root / "Other"
        other.mkdir()
        (other / "game.exe").write_bytes(program())
        self.game["exe_path"] = str(other / "game.exe")
        self.deploy("addon:auto")
        optiscaler._undeploy("7")
        self.assertIn("\\Other", optiscaler._ini_get(ini.read_text(), "ADDON", "AddonPath"))
        mine = "Z:" + str(self.root).replace("/", "\\")
        ini.write_text(optiscaler._ini_set(ini.read_text(), "ADDON", "AddonPath", mine))
        self.game["exe_path"] = str(self.exe)
        self.deploy("addon:auto")
        self.assertEqual(optiscaler._ini_get(ini.read_text(), "ADDON", "AddonPath"), mine)

    def test_an_override_that_blocks_it_is_logged(self):
        env = {"WINEDLLOVERRIDES": "dxgi=b;winmm=n,b"}
        launch_build._add_overrides(env, ["dxgi", "winmm", "d3dcompiler_47"])
        self.assertEqual(["dxgi.dll" in line for line in self.log], [True])
        self.assertIn("dxgi=b", env["WINEDLLOVERRIDES"])

    def with_optiscaler(self, load="auto"):
        release = optiscaler.OPTISCALER_HOME / "versions" / "v1"
        release.mkdir(parents=True)
        (release / "OptiScaler.dll").write_bytes(b"dll")
        (release / "OptiScaler.ini").write_text(f"[Plugins]\nLoadReshade={load}\n[Log]\nLogToFile=auto\n")
        self.replace(optiscaler, "optiscaler_installed_dir", return_value=release)
        return optiscaler.optiscaler_deploy(self.game, "dxgi.dll", str(self.root / "pfx"))

    def test_optiscaler_loads_reshade(self):
        gen = self.with_optiscaler()["gen"]
        result = self.deploy(opti_gen=gen)
        self.assertEqual((result["gen"], result["overrides"]), (gen, ["d3dcompiler_47"]))
        self.assertEqual((self.folder / "dxgi.dll").resolve().name, "OptiScaler.dll")
        self.assertEqual((self.folder / "ReShade64.dll").resolve().name, "ReShade64.dll")
        self.assertIn("LoadReshade=true", (self.folder / "OptiScaler.ini").read_text())
        optiscaler._undeploy("7")
        self.assertEqual(self.names(), {"game.exe"})
        # On for that run only: with ReShade off later, OptiScaler must not look for it.
        self.assertIn("LoadReshade=auto", optiscaler.optiscaler_game_ini(7).read_text())

    def test_a_users_own_loadreshade_wins(self):
        gen = self.with_optiscaler("false")["gen"]
        self.assertIsNone(self.deploy(opti_gen=gen))
        self.assertNotIn("ReShade64.dll", self.names())
        optiscaler._undeploy("7")
        self.assertEqual(self.names(), {"game.exe"})

    def test_removing_the_game_trashes_its_folder(self):
        from nago_launcher import removal
        trash = self.root / "trash"
        trash.mkdir()

        def move(path):
            path.rename(trash / path.name)
            return True
        folder = reshade.reshade_game_dir(7)
        for works in (False, True):
            self.deploy()
            optiscaler._undeploy("7")
            (folder / "ReShadePreset.ini").write_text("mine")
            with patch.object(removal, "_move_to_trash", side_effect=move if works else None,
                              return_value=False):
                reshade.reshade_forget_game(7, "My Game: II")
            self.assertEqual(folder.is_dir(), not works)
        self.assertEqual(list(folder.parent.iterdir()), [])
        self.assertEqual((trash / "My_Game_II_ReShade_7/ReShadePreset.ini").read_text(), "mine")

    def test_every_way_out_of_the_library_forgets_reshade(self):
        from unittest.mock import Mock
        from nago_launcher import library_page
        opti = self.replace(library_page, "optiscaler_forget_game")
        shade = self.replace(library_page, "reshade_forget_game")
        self.replace(library_page, "_wipe_entry_data")
        for kind, to_history, drops_opti in (("proton", False, True), ("proton", True, True),
                                             ("steam", False, True), ("steam", True, False)):
            with self.subTest(kind=kind, to_history=to_history):
                opti.reset_mock()
                shade.reset_mock()
                page = Mock(_all_games=[], _cards={})
                library_page.LibraryPage._drop_entry(
                    page, dict(id=9, game_type=kind, steam_opti_id=4, name="G"), to_history=to_history)
                shade.assert_called_once_with(4 if kind == "steam" else 9, "G")
                self.assertEqual(opti.called, drops_opti)

    def test_not_installed_is_only_a_warning(self):
        profile.merge_save_config({"reshade_version": "../../x"})
        self.assertIsNone(self.deploy())
        self.assertIn("not installed", self.log[-1])


class SteamTests(DialogCase):
    fixture = cases_steam_opti.SteamOptiTests.fixture
    launch_wrapper = cases_steam_opti.SteamOptiTests.launch_wrapper

    def shade_fixture(self, **options):
        self.fixture()
        home = self.home / "tools/reshade"
        for file in ("standard/ReShade32.dll", "standard/ReShade64.dll",
                     "addon/ReShade32.dll", "addon/ReShade64.dll"):
            path = home / "versions" / VERSION / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"MZ")
        (home / "compiler").mkdir()
        (home / "compiler/d3dcompiler_47.dll").write_bytes(b"MZ")
        cfg = self.home / "config.json"
        cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), reshade_version=VERSION)))
        ini = self.tools / "versions/v/OptiScaler.ini"
        ini.write_text("[Plugins]\nPath=auto\nLoadReshade=auto\n")
        self.proton.write_text("""import json,os,sys
from pathlib import Path
d = Path(sys.argv[2]).parent
ini = d / 'OptiScaler.ini'
print(json.dumps([os.environ.get('WINEDLLOVERRIDES'), os.environ.get('RESHADE_BASE_PATH_OVERRIDE', ''),
    sorted(p.name for p in d.iterdir()), ini.read_text() if ini.exists() else '']))
sys.exit(17)
""")
        self.options = dict(env="WINEDLLOVERRIDES=foo=b", **options)
        self.con.execute("UPDATE games SET game_type='steam', exe_path='123', steam_opts=?",
                         (json.dumps(self.options),))
        self.con.commit()
        shutil.copy2(self.root / "games.db", self.home / "games.db")

    def test_reshade_alone(self):
        self.shade_fixture(reshade="standard:auto")
        overrides, base, files, _ini = self.launch_wrapper()
        self.assertEqual(overrides, "foo=b;d3dcompiler_47,dxgi=n,b")
        self.assertTrue(base.endswith("\\tools\\reshade\\games\\1"), base)
        self.assertEqual(files, ["d3dcompiler_47.dll", "dxgi.dll", "game.exe"])
        self.assertEqual(list(self.folder.iterdir()), [self.image])

    def test_the_lines_names_give_way_to_the_ones_in_use(self):
        self.shade_fixture(reshade="standard:d3d9.dll")
        build = steam_options.build_line
        with patch.object(steam_options, "build_line", lambda *a, **k: build(
                *a, **k, dlls=["dxgi", "d3dcompiler_47"])):
            overrides, *_rest = self.launch_wrapper()
        self.assertEqual(overrides, "foo=b;d3dcompiler_47,d3d9=n,b")

    def test_with_optiscaler(self):
        self.shade_fixture(reshade="addon:auto", opti_nago="dxgi.dll")
        overrides, base, files, ini = self.launch_wrapper()
        self.assertTrue(base)
        self.assertIn("dxgi", overrides)
        self.assertIn("ReShade64.dll", files)
        self.assertIn("LoadReshade=true", ini)
        self.assertEqual(list(self.folder.iterdir()), [self.image])

    def test_an_old_line_still_starts_the_game_after_turning_it_off(self):
        self.shade_fixture(reshade="standard:auto")
        self.con.execute("UPDATE games SET steam_opts='{}'")
        self.con.commit()
        shutil.copy2(self.root / "games.db", self.home / "games.db")
        self.assertEqual(self.launch_wrapper(), ["foo=b", "", ["game.exe"], ""])

    def test_line_needs_the_wrapper_only_while_on(self):
        line = lambda **o: steam_options.build_line(steam_options.load_options(json.dumps(o))[0],
                                                    lambda: [], game_id=1, appid="123")
        self.assertIn("steam_opti.py", line(reshade="standard:auto"))
        self.assertNotIn("--nago-dll", line(reshade="standard:d3d9.dll"))
        self.assertNotIn("steam_opti.py", line(reshade=""))


class EditRowTests(DialogCase):
    def setUp(self):
        super().setUp()
        self.version = self.replace(row, "get_reshade_version", return_value=VERSION)

    def pick(self, combo, data):
        combo.setCurrentIndex(combo.findData(data))
        combo.activated.emit(combo.currentIndex())

    def test_choice_is_saved_per_type(self):
        def change(d):
            self.assertEqual(d.reshade.value(), "")
            self.assertFalse(d.reshade.load_as.isEnabled())
            self.pick(d.reshade.edition, "standard")
            self.pick(d.reshade.load_as, "d3d9.dll")
        self.assertEqual(self.edit(change)["reshade"], "standard:d3d9.dll")
        self.assertEqual(self.edit(lambda d: None)["reshade"], "standard:d3d9.dll")
        self.con.execute("UPDATE games SET game_type='steam', exe_path='123', reshade=''")
        self.con.commit()

        def steam(d):
            self.assertNotIn("steam_opti.py", d._st_output.toPlainText())
            self.pick(d.reshade.edition, "standard")
            self.assertIn("steam_opti.py", d._st_output.toPlainText())
        saved = self.edit(steam)
        self.assertEqual((saved["reshade"], json.loads(saved["steam_opts"])["reshade"]),
                         ("", "standard:auto"))
        self.assertEqual(json.loads(self.edit(lambda d: None)["steam_opts"])["reshade"],
                         "standard:auto")

    def test_addon_shows_its_risk_in_the_row(self):
        d = GameDialog(self.config, self.row())
        self.addCleanup(d.close)
        self.pick(d.reshade.edition, "standard")
        self.assertEqual(d.reshade.hint._full, "")
        self.pick(d.reshade.edition, "addon")
        self.assertEqual(d.reshade.value(), "addon:auto")
        self.assertEqual(d.reshade.hint._full, tips.RESHADE_ADDON_RISK)
        # What keeps ReShade from loading comes first.
        (self.root / "dxgi.dll").write_text("mod")
        d.reshade.refresh()
        self.assertIn("already has dxgi.dll", d.reshade.hint._full)

    def test_the_warning_follows_the_exe_and_optiscaler(self):
        (self.root / "dxgi.dll").write_text("mod")
        other = self.root / "other"
        other.mkdir()
        (other / "game.exe").touch()
        self.replace(row, "optiscaler_route", return_value=("nago", ""))
        d = GameDialog(self.config, dict(self.row(), reshade="standard:auto"))
        self.addCleanup(d.close)
        self.assertIn("already has dxgi.dll", d.reshade.hint._full)
        d.exe_input.setText(str(other / "game.exe"))
        self.app.processEvents()
        self.assertEqual(d.reshade.hint._full, "")
        d.exe_input.setText(str(self.exe))
        self.app.processEvents()
        self.assertIn("already has dxgi.dll", d.reshade.hint._full)
        # OptiScaler loads ReShade from its own file name.
        d._opti_dll_combo.setCurrentIndex(d._opti_dll_combo.findData("winmm.dll"))
        d._opti_mode.button(d._OPTI_NAGO).click()
        self.app.processEvents()
        self.assertEqual(d.reshade.hint._full, tips.RESHADE_VIA_OPTI)
        self.pick(d.reshade.edition, "addon")
        self.assertEqual(d.reshade.hint._full, tips.RESHADE_VIA_OPTI + tips.RESHADE_ADDON_SHORT)
        self.pick(d.reshade.edition, "standard")
        # Unless OptiScaler can't go in: then ReShade starts on its own.
        d._opti_dll_combo.setCurrentIndex(d._opti_dll_combo.findData("dxgi.dll"))
        self.app.processEvents()
        self.assertIn("already has dxgi.dll", d.reshade.hint._full)

    def test_the_users_own_reshade_and_deleting_it(self):
        own = self.root / "dxgi.dll"
        own.write_bytes(b"MZ" + "ProductName\0\0ReShade\0".encode("utf-16-le") + b"ReShadeVersion\0")
        d = GameDialog(self.config, dict(self.row(), reshade="standard:opengl32.dll"))
        self.addCleanup(d.close)
        self.assertEqual(d.reshade.hint._full,
                         "This game already has ReShade (dxgi.dll).")
        self.assertFalse(d.reshade.load_as.isEnabled())
        own.unlink()                                # in a file manager, then back to NAGO
        self.app.sendEvent(d, QEvent(QEvent.Type.WindowActivate))
        self.app.processEvents()
        self.assertEqual(d.reshade.hint._full, "")
        self.assertTrue(d.reshade.load_as.isEnabled())
        self.assertEqual(d.reshade.value(), "standard:opengl32.dll")

    def test_the_env_field_follows_reshade_and_optiscaler(self):
        d = GameDialog(self.config, self.row())
        self.addCleanup(d.close)
        self.replace(edit, "optiscaler_route", return_value=("nago", ""))
        self.replace(row, "optiscaler_route", return_value=("nago", ""))
        field = d.env_vars_input
        for own in ("", "A=1 WINEDLLOVERRIDES=winmm=n,b B=2", "WINEDLLOVERRIDES='foo=b' C=\"x y\"",
                    "WINEDLLOVERRIDES=dxgi=n,b"):
            with self.subTest(own=own):
                field.setText(own)
                shown = lambda: self.app.processEvents() or parse_dll_overrides(
                    parse_env_vars(field.text()).get("WINEDLLOVERRIDES", ""))[0]
                before = shown()
                self.pick(d.reshade.edition, "standard")
                self.assertEqual(shown(), before | {"dxgi", "d3dcompiler_47"})
                self.pick(d.reshade.load_as, "d3d9.dll")
                self.assertEqual(shown(), before | {"d3d9", "d3dcompiler_47"})
                d._opti_dll_combo.setCurrentIndex(d._opti_dll_combo.findData("version.dll"))
                d._opti_mode.button(d._OPTI_NAGO).click()       # it loads ReShade itself
                self.assertEqual(shown(), before | {"version", "d3dcompiler_47"})
                self.assertEqual(field.own_text(), own)
                d._opti_mode.button(d._OPTI_OFF).click()
                self.assertEqual(shown(), before | {"d3d9", "d3dcompiler_47"})  # their pick is back
                self.pick(d.reshade.load_as, "auto")
                self.pick(d.reshade.edition, "")
                shown()
                self.assertEqual(field.text(), own)             # as it was

    def test_typing_around_nagos_names(self):
        d = GameDialog(self.config, self.row())
        self.addCleanup(d.close)
        field = d.env_vars_input
        self.pick(d.reshade.edition, "standard")
        self.app.processEvents()
        self.assertEqual(field.text(), 'WINEDLLOVERRIDES="dxgi,d3dcompiler_47=n,b"')
        field.end(False)
        field.insert(" X=1")
        self.assertEqual(field.own_text(), "X=1")
        field.selectAll()
        field.insert('WINEDLLOVERRIDES="dxgi=b"')
        field.editingFinished.emit()
        self.assertEqual(field.text(), 'WINEDLLOVERRIDES="dxgi=b;d3dcompiler_47=n,b"')
        self.assertIn("ReShade won't load: remove dxgi from WINEDLLOVERRIDES",
                      [w._full for w in d.findChildren(_ElideLabel)])
        field.selectAll()
        field.insert("")
        field.editingFinished.emit()
        self.pick(d.reshade.edition, "")
        self.app.processEvents()
        self.assertEqual(field.text(), "")

    def test_nagos_names_are_not_saved(self):
        def turn_on(d):
            d.env_vars_input.setText("WINEDLLOVERRIDES=winmm=n,b")
            self.pick(d.reshade.edition, "standard")
            self.app.processEvents()
        self.assertEqual(self.edit(turn_on)["env_vars"], "WINEDLLOVERRIDES=winmm=n,b")

        def reopened(d):
            self.assertEqual(d.env_vars_input.text(),
                             'WINEDLLOVERRIDES="winmm,dxgi,d3dcompiler_47=n,b"')
        self.assertEqual(self.edit(reopened)["env_vars"], "WINEDLLOVERRIDES=winmm=n,b")

    def test_the_last_api_is_a_note_not_a_block(self):
        for kind, exe in (("proton", str(self.exe)), ("steam", "123")):
            for api, name in (("vk", "Vulkan"), ("dx8", "DirectX 8")):
                with self.subTest(kind=kind, api=api):
                    d = GameDialog(self.config, dict(self.row(), game_type=kind, exe_path=exe,
                                                     dx_seen=api, dx_last=api, dx_key=_DX_RULES + ":x"))
                    self.addCleanup(d.close)
                    field = d._st_env_input if kind == "steam" else d.env_vars_input
                    self.pick(d.reshade.edition, "standard")
                    self.app.processEvents()
                    self.assertIn("dxgi,d3dcompiler_47=n,b", field.text())
                    note = tips.RESHADE_LAST_API.format(name)
                    self.assertEqual(d.reshade.hint._full, note)
                    self.pick(d.reshade.edition, "addon")
                    self.assertEqual(d.reshade.hint._full, note + tips.RESHADE_ADDON_SHORT)
                    self.pick(d.reshade.edition, "")
                    self.app.processEvents()
                    self.assertEqual((d.reshade.hint._full, field.text()), ("", ""))

    def test_steam_field_and_line(self):
        self.con.execute("UPDATE games SET game_type='steam', exe_path='123'")
        self.con.commit()

        def change(d):
            line = lambda: self.app.processEvents() or d._st_output.toPlainText()
            field = d._st_env_input
            field.setText("A=1")
            self.pick(d.reshade.edition, "standard")
            self.assertIn('WINEDLLOVERRIDES="d3dcompiler_47,dxgi=n,b"', line())
            self.assertIn("--nago-dll=dxgi,d3dcompiler_47 ", line())
            self.assertEqual(field.text(), 'A=1 WINEDLLOVERRIDES="dxgi,d3dcompiler_47=n,b"')
            pasted = line()
            field.setText(pasted)                   # NAGO's own line back in
            self.assertEqual((field.own_text(), line()), ("A=1", pasted))
            self.pick(d.reshade.load_as, "d3d9.dll")
            self.assertIn("--nago-dll=d3d9,d3dcompiler_47 ", line())
            self.assertNotIn("dxgi", line())
        self.assertEqual(json.loads(self.edit(change)["steam_opts"])["env"], "A=1")

    def test_load_as_is_locked_on_auto_while_optiscaler_loads_it(self):
        self.replace(row, "optiscaler_route", return_value=("nago", ""))
        for kind, exe in (("proton", str(self.exe)), ("steam", "123")):
            with self.subTest(kind=kind):
                d = GameDialog(self.config, dict(
                    self.row(), game_type=kind, exe_path=exe, reshade="standard:d3d11.dll",
                    steam_opts=json.dumps(dict(reshade="standard:d3d11.dll"))))
                self.addCleanup(d.close)
                shown = lambda: (d.reshade.load_as.currentData(), d.reshade.load_as.isEnabled())
                self.assertEqual(shown(), ("d3d11.dll", True))
                d._opti_mode.button(d._OPTI_NAGO).click()
                self.app.processEvents()
                self.assertEqual(shown(), ("auto", False))
                self.assertEqual(d.reshade.value(), "standard:d3d11.dll")   # still saved
                d._opti_mode.button(d._OPTI_OFF).click()
                self.app.processEvents()
                self.assertEqual(shown(), ("d3d11.dll", True))

    def test_steam_says_when_optiscaler_loads_it(self):
        self.replace(row, "optiscaler_route", return_value=("nago", ""))
        d = GameDialog(self.config, dict(self.row(), game_type="steam", exe_path="123"))
        self.addCleanup(d.close)
        self.pick(d.reshade.edition, "standard")
        self.assertEqual(d.reshade.hint._full, "")
        d._opti_mode.button(d._OPTI_NAGO).click()
        self.app.processEvents()
        self.assertEqual(d.reshade.hint._full, tips.RESHADE_VIA_OPTI)
        d._opti_mode.button(d._OPTI_OFF).click()
        self.app.processEvents()
        self.assertEqual(d.reshade.hint._full, "")

    def test_protons_optiscaler_is_pointed_out(self):
        for kind, exe in (("proton", str(self.exe)), ("steam", "123")):
            with self.subTest(kind=kind):
                d = GameDialog(self.config, dict(self.row(), game_type=kind, exe_path=exe,
                                                 reshade="standard:dxgi.dll",
                                                 steam_opts=json.dumps(dict(reshade="standard:dxgi.dll"))))
                self.addCleanup(d.close)
                self.assertEqual(d.reshade.hint._full, "")
                d._opti_mode.button(d._OPTI_PROTON).click()
                self.app.processEvents()
                self.assertIn("Proton's OptiScaler uses dxgi.dll", d.reshade.hint._full)
                d._opti_mode.button(d._OPTI_OFF).click()
                self.app.processEvents()
                self.assertEqual(d.reshade.hint._full, "")

    def test_the_api_card_is_always_there(self):
        for change, text in ((dict(dx_seen=""), "Unknown API"),
                             (dict(dx_seen="dx11", dx_key="r1:x"), "Unknown API"),
                             (dict(dx_seen="dx11", dx_key=_DX_RULES + ":x"), "DirectX 11")):
            with self.subTest(change=change):
                d = GameDialog(self.config, dict(self.row(), **change))
                self.addCleanup(d.close)
                shown = [w.text() for w in d.findChildren(QLabel) if "Game uses:" in w.text()]
                self.assertEqual([text in t for t in shown], [True])

    def test_utilities_and_native_games_have_no_row(self):
        for change in (dict(is_tool=1), dict(game_type="native")):
            d = GameDialog(self.config, dict(self.row(), **change))
            self.addCleanup(d.close)
            self.assertIsNone(getattr(d, "reshade", None))

    def test_the_game_tab_never_scrolls(self):
        from nago_launcher import theme
        theme._apply_stylesheet(self.app, self.config)
        self.addCleanup(self.app.setStyleSheet, "")
        (self.root / "dxgi.dll").write_text("mod")
        shared = dict(install_dir=str(self.root), dx_seen="dx12,dx11,vk", dx_last="dx12",
                      dx_key=_DX_RULES + ":x", reshade="addon:auto",
                      steam_opts=json.dumps(dict(reshade="addon:auto")))
        for kind, exe in (("steam", "123"), ("proton", str(self.exe)), ("gog", str(self.exe))):
            for version in ("", VERSION):
                with self.subTest(kind=kind, version=version):
                    self.version.return_value = version
                    d = GameDialog(self.config, dict(self.row(), game_type=kind, exe_path=exe, **shared))
                    self.addCleanup(d.close)
                    d.show()
                    d.setFixedHeight(840)        # its height on the owner's screen
                    d._v2_go("game")
                    for _ in range(4):
                        self.app.processEvents()
                    self.assertTrue(d.reshade.hint.isVisible())
                    self.assertFalse([a for a in d.findChildren(QScrollArea)
                                      if a.isVisible() and a.verticalScrollBar().maximum()])

    def test_launch_uses_it(self):
        self.con.execute("UPDATE games SET reshade='standard:auto', prefix_path=?",
                         (str(self.root / "pfx"),))
        self.con.commit()
        deployed = dict(gen=3, overrides=["dxgi", "d3dcompiler_47"],
                        env={"RESHADE_BASE_PATH_OVERRIDE": "Z:\\x"})
        with patch.object(launch_build, "reshade_deploy", return_value=deployed) as deploy, \
                patch.object(launch_build, "optiscaler_cleanup_when_idle") as cleanup:
            env = self.plan().env
            self.assertIn("dxgi,d3dcompiler_47=n,b", env["WINEDLLOVERRIDES"])
            self.assertEqual(env["RESHADE_BASE_PATH_OVERRIDE"], "Z:\\x")
            self.assertEqual(deploy.call_args.args[1], "standard:auto")
            self.assertEqual(cleanup.call_args.args[2], 3)
            deploy.return_value = None
            self.assertNotIn("RESHADE_BASE_PATH_OVERRIDE", self.plan().env)
