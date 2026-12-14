"""Simulate Wine launches with a disposable proc tree and library database."""
from unittest.mock import Mock

from profile_case import DesktopCase
from nago_launcher import library_page, processes
from nago_launcher.library_page import LibraryPage


class GraphicsTests(DesktopCase):
    def process(self, pid, cmd, dlls="d3d11", thread="dxvk-submit", rss=100):
        base = self.root / str(pid)
        task = base / "task" / str(pid)
        task.mkdir(parents=True, exist_ok=True)
        (base / "cmdline").write_bytes(cmd + b"\0")
        (base / "statm").write_text(f"3000 {rss}")
        (base / "maps").write_text("".join(
            f"1234 r-xp /Game Files/{dll}.DLL (deleted)\n" for dll in dlls.split()))
        (task / "comm").write_text(thread + "\n")

    def scan(self, exe=b"", previous=None):
        pids = [int(p.name) for p in self.root.iterdir() if p.name.isdigit()]
        return processes._dx_scan_maps(pids, exe, previous, self.root)

    def test_rockstar_handoff_and_launcher_left_open(self):
        self.process(1, rb"C:\Rockstar Games\Launcher\Launcher.exe", rss=900)
        self.assertIsNone(self.scan(b"launcher.exe"))
        self.process(2, b"RDR2.exe", "vulkan-1 d3d12", "main")
        game = self.scan(b"launcher.exe")
        self.assertEqual(game.api, "vk")
        self.process(2, b"RDR2.exe", "")
        self.assertIs(self.scan(b"launcher.exe", game), game)

    def test_ubisoft_and_overlay_cannot_win_steam_scan(self):
        for pid, cmd in enumerate([b"upc.exe", b"UbisoftConnect.exe",
                                   b"EOSOverlayRenderer-Win64-Shipping.exe",
                                   b"Other.exe\0--type=gpu-process"], 1):
            self.process(pid, cmd, rss=900)
        self.assertIsNone(self.scan())
        self.process(5, b"Game.exe", "d3d12 d3d11 vulkan-1", "vkd3d_queue")
        self.assertEqual(self.scan(b"upc.exe").api, "dx12")
        self.assertEqual(self.scan().api, "dx12")

    def test_generic_launcher_can_be_a_game_or_hand_off(self):
        self.process(1, b"/Games/Launcher.exe", rss=900)
        first = self.scan(b"launcher.exe")
        self.assertEqual(first.api, "dx11")
        self.process(2, b"Play.exe", "d3d12", "main")
        self.assertIsNone(self.scan(b"launcher.exe", first))
        self.process(2, b"Play.exe", "opengl32", "main")
        self.assertEqual(self.scan(b"launcher.exe", first).api, "gl")

    def test_wine_path_and_non_browser_type_argument(self):
        self.process(1, b"Other.exe", rss=900)
        self.process(2, b'/bin/wine64\0"C:\\Game Files\\Demo.EXE"\0--type=solo', "d3d9")
        self.assertEqual(self.scan(b"demo.exe").api, "dx9")

    def test_switch_renderer_with_same_pid_and_lower_rss(self):
        self.process(1, b"Game.exe", "d3d12 vulkan-1", "vkd3d_queue")
        first = self.scan()
        self.assertEqual(first.api, "dx12")
        self.process(1, b"Game.exe", "d3d12 vulkan-1", "main", 50)
        self.assertEqual(self.scan(previous=first).api, "vk")

    def test_missing_sizes_do_not_merge_unrelated_apis(self):
        self.process(1, b"Game.exe", rss=0)
        self.process(2, b"Other.exe", "d3d9", rss=0)
        self.assertIsNone(self.scan())
        self.assertEqual(self.scan(b"game.exe").api, "dx11")

    def test_missing_thread_data_cannot_confirm_vulkan(self):
        self.process(1, b"Game.exe", "d3d12 vulkan-1", "vkd3d_queue")
        (self.root / "1/task/1/comm").unlink()
        self.assertIsNone(self.scan())

    def test_translation_and_legacy_rules(self):
        for dlls, thread, api in [
            ("d3d11 d3d10 vulkan-1", "dxvk-frame", "dx11"),
            ("d3d10core wined3d opengl32", "wined3d_cs", "dx10"),
            ("d3d8 d3d9", "dxvk-submit", "dx8"),
            ("ddraw ddraw_ d3d9", "dxvk-submit", "d3d7"),
            ("ddraw ddraw_ d3d9", "main", "dd2d"),
            ("ddraw", "main", "dx7"),
            ("opengl32 vulkan-1", "main", "glvk"),
            ("d3d11 d3d12", "main", None),
        ]:
            with self.subTest(dlls=dlls, thread=thread):
                self.process(1, b"Game.exe", dlls, thread)
                sample = self.scan()
                self.assertEqual(sample and sample.api, api)

    def test_session_storage_relaunch_and_uncertain_scan(self):
        con = self.connect()
        con.execute("INSERT INTO games(id,name,exe_path,dx_seen,dx_key) "
                    "VALUES (1,'Demo','demo.exe','gl','r2')")
        con.commit()
        game = dict(id=1, exe_path="demo.exe", game_type="proton")
        page = Mock(_dx_watch={}, _all_games=[game], _cards={})
        for method in ("_dx_complete", "_dx_store", "_dx_cache_set"):
            setattr(page, method, getattr(LibraryPage, method).__get__(page))
        self.replace(library_page, "_proc_tree_pids", return_value={1})
        self.replace(library_page, "_dx_scan_maps", side_effect=(
            lambda pids, exe, previous: self.scan(exe, previous)))
        LibraryPage._dx_arm(page, game, 1)
        stale = page._dx_watch[1]
        for dlls, seen, last in [("d3d11", "dx11", "dx11"), ("d3d9", "dx11,dx9", "dx9"),
                                 ("", "dx11,dx9", "dx9")]:
            self.process(1, b"Demo.exe", dlls)
            LibraryPage._dx_arm(page, game, 1)
            page._dx_complete(1, stale)
            LibraryPage._dx_scan_worker(page, 1, page._dx_watch[1], False)
            LibraryPage._dx_finish(page, 1)
            self.assertEqual(tuple(con.execute(
                "SELECT dx_seen,dx_last FROM games WHERE id=1").fetchone()), (seen, last))
            self.assertEqual(game["dx_last"], last)
