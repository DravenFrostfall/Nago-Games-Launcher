"""Exercise Add Game's two commits and the actual Linux filesystem rename."""
from pathlib import Path
from unittest.mock import patch

from nago_launcher import config, db, prefix, prefix_install as install
from nago_launcher.prefix_paths import prefix_directories
from profile_case import ProfileCase


class PrefixInstallTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.folder = self.root / "prefixes"
        self.folder.mkdir()
        config.merge_save_config({"prefixes_path": str(self.folder)})
        self.target = self.folder / "Final_Title@1"

    def prepare(self, name="Installer"):
        self.source = install.create_pending_prefix(name)
        self.exe = self.source / "drive_c" / "demo.exe"
        self.exe.parent.mkdir()
        self.exe.write_bytes(b"fixture")
        self.data = dict(name="Final Title", exe_path=str(self.exe), game_type="proton",
                         proton_path="", umu_enabled=1, umu_gameid="", umu_store="",
                         launch_args="", env_vars="", pre_launch_cmd="", post_exit_cmd="",
                         install_dir=str(self.exe.parent), tmp_prefix_path=str(self.source),
                         tmp_prefix_identity=install.pending_identity(self.source))

    def assert_entry(self, folder):
        row = db.db_get_game(1)
        self.assertEqual(row["prefix_path"], str(folder))
        self.assertEqual(row["install_dir"], str(folder / "drive_c"))
        self.assertEqual(row["exe_path"], str(folder / "drive_c" / "demo.exe"))
        self.assertEqual(Path(row["exe_path"]).read_bytes(), b"fixture")
        self.assertEqual(self.con.execute("SELECT * FROM prefix_moves").fetchall(), [])

    def test_exclusive_reservation_and_discovery(self):
        with patch.object(install.secrets, "token_hex", side_effect=["a"*16, "a"*16, "b"*16]):
            self.prepare("")
            other = install.create_pending_prefix("")
        self.assertNotEqual(self.source, other)
        self.assertTrue(other.name.startswith("NewGame@tmp-"))
        legacy = self.folder / "Demo@tmp123456"
        legacy.mkdir()
        self.assertEqual(set(prefix_directories(self.folder)), {legacy, self.source, other})
        self.assertEqual(self.exe.read_bytes(), b"fixture")

    def test_pending_container_is_protected_even_with_wine_files(self):
        from nago_launcher import removal
        self.prepare()
        container = self.source.parent
        (container / "drive_c").mkdir()
        (container / "system.reg").touch()
        self.assertIn("protected", removal._prefix_refusal(container, None))

    def test_long_unicode_names_keep_id_and_token(self):
        name = "日本語" * 100
        self.prepare(name)
        self.data["name"] = name
        gid, path, warning = install.insert_entry(self.con, self.data, "")
        self.assertFalse(warning)
        self.assertTrue(Path(path).name.endswith(f"@{gid}"))
        self.assert_entry(Path(path))

    def test_missing_custom_root_and_redirected_staging_folder(self):
        self.folder.rmdir()
        with self.assertRaises(OSError):
            install.create_pending_prefix("Demo")
        self.assertFalse(self.folder.exists())
        self.folder.mkdir()
        (self.folder / ".pending").symlink_to(self.root)
        with self.assertRaises(OSError):
            install.create_pending_prefix("Demo")

    def test_changed_title_finalizes_and_updates_dialog_paths(self):
        self.prepare()
        self.assertEqual(install.insert_entry(self.con, self.data, ""), (1, str(self.target), ""))
        self.assertFalse(self.source.exists())
        self.assert_entry(self.target)
        self.assertEqual(self.data["exe_path"], db.db_get_game(1)["exe_path"])

    def test_gog_external_paths_untouched(self):
        self.prepare()
        path = str(self.source) + "-other"
        self.data.update(game_type="gog", exe_path=path+"/demo.exe", install_dir=path)
        install.insert_entry(self.con, self.data, "")
        row = db.db_get_game(1)
        self.assertEqual((row["exe_path"], row["install_dir"]), (path+"/demo.exe", path))
        self.assertTrue(self.target.exists())

    def test_shared_tool_is_never_moved(self):
        self.prepare()
        self.data.update(is_tool=1, tmp_prefix_path="")
        install.insert_entry(self.con, self.data, str(self.source))
        self.assert_entry(self.source)
        self.assertFalse(db.db_get_game(1)["prefix_owned"])

    def test_replaced_source_never_adopted(self):
        self.prepare()
        self.source.rename(self.root / "saved")
        self.source.mkdir()
        with self.assertRaises(OSError):
            install.insert_entry(self.con, self.data, "")
        self.assertIsNone(self.con.execute("SELECT id FROM games").fetchone())
        self.assertFalse(self.target.exists())

    def test_even_empty_destination_cannot_be_replaced(self):
        self.prepare()
        self.target.mkdir()
        before = self.target.stat().st_ino
        self.assertTrue(install.insert_entry(self.con, self.data, "")[2])
        self.assertEqual(self.target.stat().st_ino, before)
        self.assert_entry(self.source)

    def test_busy_prefix_kept(self):
        self.prepare()
        with patch.object(install, "prefix_in_use_reason", return_value="Busy"):
            self.assertIn("Busy", install.insert_entry(self.con, self.data, "")[2])
        self.assert_entry(self.source)

    def test_sql_failure_before_rename(self):
        self.prepare()
        self.con.execute("""CREATE TRIGGER fail BEFORE UPDATE OF exe_path ON games
                            BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        self.assertTrue(install.insert_entry(self.con, self.data, "")[2])
        self.assert_entry(self.source)

    def test_failed_commit_reverses_move(self):
        self.prepare()
        self.con.executescript("""
            CREATE TABLE invalid(owner REFERENCES games(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TRIGGER fail AFTER UPDATE OF exe_path ON games
            BEGIN INSERT INTO invalid VALUES(-1); END;
        """)
        with patch.object(install, "_move", wraps=install._move) as move:
            self.assertTrue(install.insert_entry(self.con, self.data, "")[2])
            self.assertEqual(move.call_count, 2)
        self.assert_entry(self.source)

    def interrupt(self, after):
        self.prepare()
        rename = install._move

        def stop(source, target):
            if after:
                rename(source, target)
            raise KeyboardInterrupt

        with patch.object(install, "_move", stop), self.assertRaises(KeyboardInterrupt):
            install.insert_entry(self.con, self.data, "")

    def test_restart_before_move(self):
        self.interrupt(False)
        db.init_db()
        self.assert_entry(self.source)

    def test_restart_after_move_is_idempotent(self):
        self.interrupt(True)
        db.init_db()
        db.init_db()
        self.assert_entry(self.target)

    def test_restart_defers_unverified_target_without_recreating_source(self):
        self.interrupt(True)
        original = self.target.rename(self.root / "saved")
        self.target.mkdir()
        db.init_db()
        row = db.db_get_game(1)
        self.assertEqual(row["prefix_path"], str(self.source))
        self.assertTrue(prefix.prepare_prefix_for_run(row)[1])
        self.assertFalse(self.source.exists())
        self.target.rmdir()
        original.rename(self.target)
        db.init_db()
        self.assert_entry(self.target)

    def test_installer_reports_physical_path_under_linked_root(self):
        alias = self.root / "linked"
        alias.symlink_to(self.folder)
        config.merge_save_config({"prefixes_path": str(alias)})
        self.prepare()
        self.data.update(exe_path=str(self.exe.resolve()), install_dir=str(self.exe.parent.resolve()))
        install.insert_entry(self.con, self.data, "")
        self.assert_entry(alias / self.target.name)

    def test_restart_after_move_with_reused_source(self):
        self.interrupt(True)
        self.source.mkdir()
        marker = self.source / "unrelated"
        marker.touch()
        db.init_db()
        self.assert_entry(self.target)
        self.assertTrue(marker.exists())

    def test_unverified_replacement_is_blocked_until_recovery(self):
        from nago_launcher import saves, removal
        self.interrupt(False)
        original = self.source.rename(self.root / "saved")
        self.source.mkdir()
        (self.source / "drive_c").mkdir()
        (self.source / "system.reg").touch()
        db.init_db()
        row = db.db_get_game(1)
        self.assertTrue(prefix.prepare_prefix_for_run(row)[1])
        self.assertTrue(prefix.prepare_prefix_for_run({}, override=str(self.source))[1])
        self.assertIsNone(saves.save_prefix(row))
        self.assertIsNone(removal.prefix_delete_plan(row)["pfx"])
        original.rename(self.target)
        db.init_db()
        self.assert_entry(self.target)

    def test_move_destination_reserved_until_recovery(self):
        from nago_launcher import prefix_recovery, removal
        self.interrupt(True)
        (self.target / "system.reg").touch()
        claims = prefix_recovery.prefix_claims(self.con, 2)
        self.assertFalse(prefix_recovery.available(self.target, claims))
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertIn("unfinished", removal._prefix_refusal(self.target, None, {}))
        db.init_db()
        self.assert_entry(self.target)
