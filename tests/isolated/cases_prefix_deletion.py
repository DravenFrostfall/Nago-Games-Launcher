"""Prefix deletion checks against disposable folders. Never invoke a real Trash."""
import os
from pathlib import Path
from unittest.mock import patch

from nago_launcher import config, db, prefix, removal
from nago_launcher.game_editor import saving
from profile_case import ProfileCase


class PrefixDeletionTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.prefixes = self.root / "prefixes"
        self.prefixes.mkdir()
        config.merge_save_config({"prefixes_path": str(self.prefixes)})
        self.folder = self.prefixes / "Demo@42"
        self.make_prefix(self.folder)
        # Real deletion under /tmp is forbidden. Only waive this location check.
        self.location = self.replace(removal, "_unsafe_delete_target", return_value="")
        self.replace(prefix.shutil, "which", return_value="gio")
        self.trash = self.replace(prefix.subprocess, "run")
        self.trash.return_value.returncode = 1

    def make_prefix(self, folder):
        (folder / "drive_c").mkdir(parents=True)
        (folder / "system.reg").write_text("WINE REGISTRY Version 2\n")

    def test_nested_prefix_is_not_a_borrower(self):
        nested = self.folder / "tools" / "Other@1"
        self.make_prefix(nested)
        con = self.connect()
        con.execute("INSERT INTO games(name,game_type,exe_path,prefix_path,prefix_owned) "
                    "VALUES ('Other','proton','other.exe',?,1)", (str(nested),))
        con.commit()
        plan = removal.prefix_delete_plan(dict(id=42, game_type="proton", prefix_owned=1,
                                               prefix_path=str(self.folder)))
        self.assertIsNone(plan["pfx"])
        self.assertIn("Other", plan["why"])

    def test_running_nested_prefix_blocks_trash_without_a_library_entry(self):
        active = str(self.folder / "tools" / "other")
        with patch.object(prefix, "iter_wine_prefixes", return_value=[(None, active)]):
            prefix._trash_or_delete_path(self.folder)
        self.trash.assert_not_called()

    def test_numeric_suffix_does_not_authorize_trashing_unrelated_files(self):
        for name in ("Album_42", "Album@42"):
            folder = self.prefixes / name
            folder.mkdir()
            (folder / "photos").touch()
            self.assertFalse(removal._safe_prefix_folder(folder))
            self.assertEqual(prefix._trash_or_delete_path(folder), "failed")
        self.trash.assert_not_called()

    def test_external_markers_cannot_authorize_trashing_parent(self):
        parent = self.root / "ordinary"
        parent.mkdir()
        (parent / "pfx").symlink_to(self.folder)
        self.assertFalse(removal._safe_prefix_folder(parent))
        for marker in ("drive_c", "system.reg"):
            (parent / marker).symlink_to(self.folder / marker)
        self.assertFalse(removal._safe_prefix_folder(parent))

    def test_real_nested_and_umu_layouts_are_supported(self):
        (self.folder / "pfx").symlink_to(".")
        self.assertTrue(removal._safe_prefix_folder(self.folder))
        nested = self.prefixes / "Legacy_3"
        self.make_prefix(nested / "pfx")
        self.assertTrue(removal._safe_prefix_folder(nested))

    def test_steam_path_hidden_by_parent_link_is_refused(self):
        steam = self.root / "steamapps" / "compatdata" / "123"
        self.make_prefix(steam / "pfx")
        alias = self.root / "drive"
        alias.symlink_to(steam)
        for folder in (steam / "pfx", alias / "pfx"):
            self.assertIn("Steam", removal._prefix_refusal(folder))

    def test_location_rules_apply_to_both_spellings(self):
        link = self.root / "link"
        link.symlink_to(self.prefixes)
        alias = link / self.folder.name
        for protected in (alias, self.folder):
            self.location.side_effect = lambda path, **kwargs: "protected" if Path(path) == protected else ""
            self.assertIn("protected", removal._prefix_refusal(alias))

    def test_busy_prefix_aliases_prevent_trash(self):
        alias = self.root / "alias"
        alias.symlink_to(self.folder)
        (self.folder / "pfx").symlink_to(".")
        proc = self.root / "123"
        proc.mkdir()
        with patch.object(Path, "iterdir", return_value=[proc]):
            for spelling in (self.folder, self.folder / "pfx", alias, alias / "pfx"):
                with self.subTest(path=spelling):
                    (proc / "environ").write_bytes(f"FOO=1\0WINEPREFIX={spelling}\0".encode())
                    prefix._trash_or_delete_path(self.folder)
                    self.trash.assert_not_called()
            (proc / "environ").write_bytes(f"WINEPREFIX={self.folder}0\0".encode())
            prefix._trash_or_delete_path(self.folder)
            self.trash.assert_called_once()
            self.assertTrue(self.folder.exists())

    def test_unavailable_process_list_blocks_trash(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            prefix._trash_or_delete_path(self.folder)
        self.trash.assert_not_called()

    def test_unavailable_ownership_check_blocks_borrower(self):
        game = dict(id=42, game_type="proton", prefix_owned=0, prefix_path=str(self.folder))
        with patch.object(removal, "_db_rows", side_effect=[None, []]):
            self.assertIsNone(removal.prefix_delete_plan(game)["pfx"])

    def test_same_name_different_borrower_requires_new_confirmation(self):
        con = self.connect()
        for gid in (1, 2):
            con.execute("DELETE FROM games")
            con.execute("INSERT INTO games(id,name,game_type,exe_path,prefix_path,prefix_owned) "
                        "VALUES (?, 'Tool', 'proton', 'tool.exe', ?, 0)", (gid, str(self.folder)))
            con.commit()
            if gid == 1:
                plan = removal.prefix_delete_plan(dict(id=42, game_type="proton", prefix_owned=1,
                                                       prefix_path=str(self.folder)))
                self.assertEqual(plan["sharers"], ["Tool"])
                self.assertTrue(removal._safe_prefix_folder(self.folder, 42, confirmed=plan["confirmed"]))
        prefix._trash_or_delete_path(self.folder, exclude_id=42, confirmed=plan["confirmed"])
        self.trash.assert_not_called()

    def test_replaced_folder_during_safety_checks_is_kept(self):
        def replace_folder(path):
            path.rename(self.root / "original")
            self.make_prefix(path)
            return ""
        with patch.object(prefix, "prefix_in_use_reason", side_effect=replace_folder):
            prefix._trash_or_delete_path(self.folder)
        self.trash.assert_not_called()

    def test_incomplete_installer_prefix_is_kept_and_reported(self):
        folder = self.prefixes / "Demo@tmp123"
        folder.mkdir()
        with patch.object(saving.NAGOMessageBox, "warning") as warn:
            saving.trash_temp_prefix(None, folder)
        self.assertIn(str(folder), warn.call_args.args[2])
        self.assertTrue(folder.exists())
        self.trash.assert_not_called()


class PrefixLocationTests(ProfileCase):
    def test_atomic_home_exception_is_limited_to_own_prefix_trash(self):
        home = Path("/var/home/owner")
        folder = str(home / "Games" / "Demo@42")
        with (patch.object(Path, "home", return_value=home),
              patch.object(removal, "_protected_dirs", return_value={str(home)}),
              patch.object(removal, "_real", side_effect=str),
              patch.object(os.path, "ismount", return_value=False),
              patch.object(os, "lstat") as stat):
            stat.return_value.st_uid = os.getuid()
            self.assertFalse(removal._unsafe_delete_target(folder, prefix_trash=True))
            self.assertTrue(removal._unsafe_delete_target(folder))
            for path in (str(home), "/var/home/owner2/Games", "/var/lib/demo"):
                self.assertTrue(removal._unsafe_delete_target(path, prefix_trash=True))
