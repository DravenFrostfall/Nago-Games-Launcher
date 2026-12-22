"""Contracts shared by the library, dialogs and launch paths."""
import os
from pathlib import Path
from types import SimpleNamespace

from profile_case import DesktopCase
from nago_launcher import config as profile, db, optiscaler, processes, proton, runners, wine_reg
from nago_launcher.gog import UMU_DEFAULT_SENTINEL
from nago_launcher.install_detect import _InstalledExePicker
from nago_launcher.library_page import LibraryPage
from nago_launcher.saves_ui import ManualPathsDialog, RestoreVersionPickerDialog


class SharedHelpers(DesktopCase):
    def test_edit_uses_add_defaults_and_preserves_owned_columns(self):
        con = self.connect()
        data = dict(name="Test", exe_path="demo.exe", game_type="proton",
                    proton_path="", umu_enabled=1, umu_gameid="", umu_store="",
                    launch_args="", env_vars="", pre_launch_cmd="", post_exit_cmd="")
        game_id = db.db_insert_game(con, data, "/shared")
        row = db.db_get_game(game_id, con=con)
        self.assertIsNone(db.db_get_game(game_id + 1, con=con))
        self.assertEqual((row["video_decode_mode"], row["upscale_model"],
                          row["use_ludusavi"]), ("default", "fast", 1))
        con.execute("UPDATE games SET playtime_minutes=42, use_ludusavi=0 WHERE id=?", (game_id,))
        db.db_update_game(con, game_id, dict(data, name="Edited", prefix_owned=1,
                                           prefix_path="", playtime_minutes=0, id=99))
        con.commit()
        self.assertEqual(db.db_get_game(game_id), dict(row, name="Edited", playtime_minutes=42))

    def test_old_esync_switch_moves_to_the_env_field_once(self):
        con = self.connect()
        data = dict(name="Test", exe_path="demo.exe", game_type="proton",
                    proton_path="", umu_enabled=1, umu_gameid="", umu_store="",
                    launch_args="", env_vars="", pre_launch_cmd="", post_exit_cmd="")
        cases = {
            db.db_insert_game(con, dict(data, exe_path=f"{i}.exe", no_esync=off, env_vars=env), ""): want
            for i, (off, env, want) in enumerate((
                (1, "", "PROTON_NO_ESYNC=1"),
                (1, "A=1", "A=1 PROTON_NO_ESYNC=1"),
                (1, "PROTON_NO_ESYNC=0", "PROTON_NO_ESYNC=0"),
                (0, "A=1", "A=1")))}
        con.commit()
        for _ in range(2):          # runs on every start, changes a game once
            db.init_db()
            for game_id, want in cases.items():
                row = db.db_get_game(game_id)
                self.assertEqual((row["env_vars"], row["no_esync"]), (want, 0))

    def test_browse_folder_merges_newer_profile_values(self):
        config = profile.load_config()
        profile.merge_save_config({"other": 12})
        profile.remember_browse_dir(config, self.root / "game.exe")
        self.assertEqual(config["last_browse_dir"], str(self.root))
        saved = profile.load_config()
        self.assertEqual(saved["last_browse_dir"], str(self.root))
        self.assertEqual(saved["other"], 12)

    def test_umu_defaults_and_installed_script(self):
        self.replace(runners, "find_umu_run", return_value="/fake/umu-run")
        script = self.root / "proton"
        script.touch()
        alias = self.root / "alias"
        alias.symlink_to(script)
        for value, expected in [("", "GE-Proton"), ("GE-Proton", "GE-Proton"),
                                (UMU_DEFAULT_SENTINEL, UMU_DEFAULT_SENTINEL),
                                (str(script), str(self.root)), (str(alias), str(self.root))]:
            with self.subTest(value=value):
                self.assertEqual(proton.umu_proton_arg(value), expected)
                runner = runners.windows_runner(value, {})
                self.assertEqual(runner.proton_arg, expected)

    def test_busy_prefix_skips_self_only_for_registry(self):
        own = self.root / str(os.getpid())
        peer = self.root / str(os.getpid() + 1)
        for proc in (own, peer):
            proc.mkdir()
            (proc / "environ").write_bytes(b"X=1\0WINEPREFIX=/demo/pfx\0")
        self.replace(Path, "iterdir", return_value=[own, peer])
        self.assertTrue(wine_reg._prefix_busy("/demo"))
        self.assertEqual(optiscaler._prefix_busy("/demo"), 2)
        (peer / "environ").unlink()
        self.assertFalse(wine_reg._prefix_busy("/demo"))
        self.assertEqual(optiscaler._prefix_busy("/demo"), 1)

    def test_prefix_menu_and_action_only_match_exact_paths(self):
        kill = self.replace(os, "kill")
        entries = []
        for pid, path in enumerate(["/demo", "/demo/pfx", "/demo2"], start=20):
            proc = self.root / str(pid)
            proc.mkdir()
            (proc / "environ").write_bytes(f"WINEPREFIX={path}\0".encode())
            entries.append(proc)
        self.replace(Path, "iterdir", return_value=entries)
        self.assertEqual(processes._count_wineprefix_processes("/demo"), 1)
        kill.assert_not_called()
        self.assertEqual(processes._kill_wineprefix_processes("/demo"), 1)
        kill.assert_called_once_with(20, processes.signal.SIGKILL)

    def test_unavailable_proc_blocks_direct_registry_edits(self):
        self.replace(Path, "iterdir", side_effect=PermissionError)
        self.assertTrue(wine_reg._prefix_busy("/demo"))
        self.assertEqual(optiscaler._prefix_busy("/demo"), 0)

    def test_running_peers_include_tools_and_exclude_current_game(self):
        page = LibraryPage(profile.load_config())
        self.addCleanup(page.deleteLater)
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        game = dict(id=1, name="Game", game_type="proton", prefix_path=str(self.root))
        tool = dict(game, id=2, name="Tool", is_tool=1, proton_path="GE-Proton",
                    prefix_path=str(alias / "pfx"))
        page = page.lifecycle
        page._entries = {1: game}
        page._running_games = {1: {}}
        page.peer = SimpleNamespace(_entries={2: tool}, _running_games={2: {}})
        args = (str(self.root), 1)
        self.assertEqual(page._prefix_peers_running(*args), ["Tool"])
        self.assertEqual(page._prefix_peer_runner_mismatch(*args, "GE-Proton"), [])
        self.assertEqual(page._prefix_peer_runner_mismatch(*args, "Other"), ["Tool"])

    def test_dialog_sizes_survive_reopen_in_existing_formats(self):
        self.replace(RestoreVersionPickerDialog, "_start_sizing")
        for key, create in [
                ("installed_exe_picker", lambda: _InstalledExePicker([], [], str(self.root))),
                ("manual_paths_dialog", lambda: ManualPathsDialog({}, [])),
                ("restore_picker_size", lambda: RestoreVersionPickerDialog(None, "Game", "Game", []))]:
            with self.subTest(key=key):
                profile.merge_save_config({key: None})
                first = create()
                first.resize(840, 620)
                first.reject()
                expected = ([840, 620] if key == "restore_picker_size"
                            else {"width": 840, "height": 620})
                self.assertEqual(profile.load_config()[key], expected)
                second = create()
                self.assertEqual(second.size(), first.size())
                second.reject()
