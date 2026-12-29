"""Use real SQLite migrations and filesystem fixtures. Never delete a game."""
from unittest.mock import Mock, patch

from nago_launcher import backup_engine as backups, config as profile, db, prefix, removal
from profile_case import ProfileCase


class StorageTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.replace(backups, "GAME_BACKUPS", self.root / "backups" / "games")
        self.replace(removal, "NAGO_SAVE_BACKUPS", self.root / "backups")

    def test_existing_database_migrates_twice_without_resetting_hdr_or_options(self):
        con = self.connect()
        con.executescript("""
            CREATE TABLE games(id INTEGER PRIMARY KEY, name TEXT, exe_path TEXT,
                game_type TEXT, env_vars TEXT, hdr_enabled INTEGER, gamescope_enabled INTEGER,
                mangohud_enabled INTEGER, upscale_enabled INTEGER, playtime_minutes INTEGER, cover_path TEXT);
            INSERT INTO games VALUES (1,'Demo','123','steam','A=B',1,1,1,1,42,'');
            INSERT INTO games VALUES (2,'Demo','demo.exe','proton','A=C',1,1,1,1,15,'');
        """)
        for _ in range(2):
            db.init_db()
            rows = con.execute("SELECT id,env_vars,hdr_enabled,gamescope_enabled,"
                               "mangohud_enabled,upscale_enabled,playtime_minutes,"
                               "prefix_owned,steam_opts FROM games ORDER BY id").fetchall()
            self.assertEqual(rows, [(1, "A=B", 1, 0, 0, 0, 42, 1, ""),
                                    (2, "A=C", 1, 1, 1, 1, 15, 1, "")])
            self.assertEqual(con.execute("SELECT SUM(proton_fps) FROM games").fetchone()[0], 0)
            # Old Overlay=MangoHud becomes MangoHud limiter + overlay; Steam
            # gets no overlay (its launch options carry MangoHud instead).
            self.assertEqual(con.execute("SELECT fps_limiter, fps_overlay FROM games "
                                         "ORDER BY id").fetchall(), [(1, 0), (1, 1)])
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_history_restores_categories_and_backup_identity_without_overriding_args(self):
        db.init_db()
        con = self.connect()
        con.execute("INSERT INTO games(name,game_type,exe_path,playtime_minutes,env_vars,"
                    "launch_args,ludusavi_title,ludusavi_confirmed) "
                    "VALUES ('Demo','proton','demo.exe',42,'KEY=old','--old','Demo Saves',1)")
        con.commit()
        cat = db.db_add_category("RPG")
        db.db_set_game_categories(1, [cat])
        cursor = con.execute("SELECT * FROM games WHERE id=1")
        game = dict(zip([c[0] for c in cursor.description], cursor.fetchone()))
        removal.history_add(game)
        db.db_rename_category(cat, "Role Playing")
        con.execute("DELETE FROM games WHERE id=1")
        self.assertEqual(con.execute("SELECT * FROM game_categories").fetchall(), [])
        con.execute("INSERT INTO games(name,game_type,exe_path,launch_args) "
                    "VALUES ('Demo','proton','demo.exe','--new')")
        removal.restore_from_history(con, 2, "proton", "", "demo.exe", "Demo", {"launch_args": "--new"})
        row = con.execute("SELECT playtime_minutes,env_vars,launch_args,ludusavi_title,"
                          "ludusavi_confirmed,backup_key FROM games WHERE id=2").fetchone()
        self.assertEqual(row, (42, "KEY=old", "--new", "Demo Saves", 1, "1"))
        self.assertEqual(db.db_get_game_categories(2), [cat])
        self.assertEqual(removal.history_rows(), [])
        self.assertEqual(backups.backup_root(dict(id=2, backup_key=row[-1])), backups.backup_root(game))

    def test_same_title_and_manual_auto_backups_do_not_collide(self):
        a = dict(id=1, name="Demo", game_type="steam")
        b = dict(id=2, name="Demo", game_type="gog")
        roots = {backups.backup_root(g, kind) for g in (a, b) for kind in ("manual", "auto")}
        self.assertEqual(len(roots), 4)
        for folder in roots:
            folder.mkdir(parents=True)
        self.assertEqual(removal._game_backup_dirs(a, [b]), [backups.backup_root(a).parent])

    def test_linked_titles_and_indexes_only_visible_for_own_backups(self):
        game = dict(id=4, game_type="proton")
        root = backups.backup_root(game)
        root.mkdir(parents=True)
        external = self.root / "external"
        external.mkdir()
        (external / "mapping.yaml").write_text("name: Demo")
        (root / "Demo").symlink_to(external)
        (root / "Other").mkdir()
        mapping = self.root / "other.yaml"
        mapping.write_text("name: Other")
        (root / "Other/mapping.yaml").symlink_to(mapping)
        self.assertEqual(backups._titles_in(root, recovery=True), [])
        from nago_launcher import saves_ui
        with patch.object(saves_ui, "_trash_only") as trash:
            for title in ("Demo", "Other"):
                self.assertIn("read-only", saves_ui.delete_backup_version(str(root), title, "snapshot"))
                self.assertIn("read-only", saves_ui.delete_all_backups([root / title]))
            trash.assert_not_called()
        with patch.object(backups, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.side_effect = lambda args, **kw: {
                "games": {args[-1]: {"backups": [{"name": "snapshot"}]}}}
            self.assertEqual([v["title"] for v in backups.versions(game, "")], ["Demo", "Other"])

    def test_previous_install_prompts_only_on_overwrite(self):
        from nago_launcher.game_editor import backups as ui
        host = Mock(game={"name": "Demo"})
        host._restore_blocked_by_running.return_value = False
        version = dict(kind="manual", root="old", name="v1", legacy=False, recovery="252")
        picker = self.replace(ui, "RestoreVersionPickerDialog").return_value
        picker.exec.return_value = ui.QDialog.DialogCode.Accepted
        picker.chosen.return_value = ("old", "v1", "Demo")
        picker.deleted_any = False
        question = self.replace(ui.NAGOMessageBox, "question", return_value=ui.QMessageBox.StandardButton.No)
        jobs = self.replace(ui, "run_job")

        def preview(overwrite):
            ui.GameBackups._bk_show_versions(host, "Demo", [version], -1)
            self.assertIs(jobs.call_args.args[0], backups.restore_plan)
            plan = dict(files=["save"], overwrite=overwrite, destination="/new/drive_c")
            jobs.call_args.kwargs["on_done"](plan)
            return plan

        plan = preview(0)
        question.assert_not_called()
        self.assertIs(jobs.call_args.args[0], backups.restore)
        self.assertIs(jobs.call_args.kwargs["approved"], plan)
        preview(1)
        question.assert_called_once()
        self.assertIs(jobs.call_args.args[0], backups.restore_plan)

    def test_reinstall_finds_kept_versions_and_restores_to_borrowed_prefix(self):
        db.init_db()
        con = self.connect()
        title = "Red Dead Redemption 2"
        current = self.root / "Rockstar"
        drive = current / "pfx" / "drive_c"
        drive.mkdir(parents=True)
        con.execute("INSERT INTO games(id,name,game_type,exe_path,prefix_path,prefix_owned,"
                    "ludusavi_title) VALUES (300,?,'proton','RDR2.exe',?,0,?)",
                    (title, str(current), title))
        con.execute("INSERT INTO games(id,name,game_type,exe_path,backup_key) "
                    "VALUES (301,'Other','proton','other.exe','253')")
        con.commit()
        game = db.db_get_game(300)
        for key in (252, 253, 254):
            for kind in backups.KINDS:
                folder = backups.backup_root(dict(id=key), kind) / title
                folder.mkdir(parents=True)
                (folder / "mapping.yaml").write_text("name: " + (title if key != 254 else "Other"))
        (backups.GAME_BACKUPS / "255").symlink_to(backups.GAME_BACKUPS / "252")
        with patch.object(backups, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.return_value = {"games": {title: {"backups": [{"name": "snapshot"}]}}}
            self.assertEqual(backups.versions_for_restore(game, title), [])
            con.execute("UPDATE games SET ludusavi_confirmed=1 WHERE id=300")
            con.commit()
            self.assertEqual(backups.versions(game, title), [])
            rows = backups.versions_for_restore(game, title)
            self.assertEqual([(v["recovery"], v["kind"]) for v in rows],
                             [("252", "manual"), ("252", "auto"), ("252", "before")])
            old = self.root / "deleted"
            api.run.return_value = {"games": {title: {"files": {str(old / "drive_c/save"): {}}}}}
            plan = backups.restore_plan(game, title, rows[0])
            self.assertEqual(plan["files"], [str(drive / "save")])
            self.assertEqual(plan["destination"], str(drive))
            for path in (str(self.root / "different"), ""):
                con.execute("UPDATE games SET prefix_path=? WHERE id=300", (path,))
                con.commit()
                with self.assertRaisesRegex(backups.EngineError, "prefix changed"):
                    backups.restore(game, title, rows[0], approved=plan)
                self.assertFalse(any("--force" in c.args[0] for c in api.run.call_args_list))
            con.execute("UPDATE games SET prefix_path=? WHERE id=300", (str(current),))
            con.commit()
            drive.rename(current / "original")
            drive.mkdir()
            with self.assertRaisesRegex(backups.EngineError, "destinations changed"):
                backups.restore(game, title, rows[0], approved=plan)
            self.assertFalse(any("--force" in c.args[0] for c in api.run.call_args_list))
            plan = backups.restore_plan(game, title, rows[0])
            api.reset_mock()
            with self.assertRaises(backups.EngineError):
                backups.restore(game, title, rows[0])
            backups.restore(game, title, rows[0], approved=plan)
            api.rewrite.assert_called_once_with(redirects=plan["redirects"])
            self.assertFalse(old.exists())
            self.assertEqual(db.db_get_game(300)["backup_key"], "")
            api.run.return_value = {"games": {title: {"files": {str(self.root / "outside"): {}}}}}
            with self.assertRaisesRegex(backups.EngineError, "outside"):
                backups.restore_plan(game, title, rows[0])
            (drive / "link").symlink_to(self.root)
            linked = str(old / "drive_c/link/outside")
            api.run.return_value = {"games": {title: {"files": {linked: {}}}}}
            with self.assertRaisesRegex(backups.EngineError, "outside"):
                backups.restore_plan(game, title, rows[0])
            con.execute("UPDATE games SET backup_key='252' WHERE id=301")
            con.commit()
            with self.assertRaisesRegex(backups.EngineError, "changed"):
                backups.restore(game, title, rows[0], approved=plan)

    def test_restore_previews_selected_version_and_redirects_before_writing(self):
        current = self.root / "current"
        (current / "pfx" / "drive_c").mkdir(parents=True)
        db.init_db()
        con = self.connect()
        con.execute("INSERT INTO games(id,name,game_type,exe_path,prefix_path) "
                    "VALUES (4,'Demo','proton','demo.exe',?)", (str(current),))
        con.commit()
        game = db.db_get_game(4)
        version = dict(name="snapshot-1", title="Original title", root=str(backups.backup_root(game)))
        old = self.root / "old"
        save = str(old / "drive_c" / "save.dat")
        data = {"games": {"Original title": {"files": {save: {"change": "Different"}}}}}
        with patch.object(backups, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.return_value = data
            result = backups.restore(game, "Renamed", version)
            self.assertEqual([c[0] for c in api.method_calls], ["run", "rewrite", "run"])
            preview, write = [c.args[0] for c in api.run.call_args_list]
            self.assertIn("--preview", preview)
            self.assertNotIn("--force", preview)
            self.assertIn("--force", write)
            for args in (preview, write):
                self.assertEqual(args[-4:], ["--backup", "snapshot-1", "--", "Original title"])
            api.rewrite.assert_called_once_with(redirects=[{"source": str(old),
                                                           "target": str(current / "pfx")}])
            self.assertTrue(result["redirected"])
            self.assertEqual(result["fileCount"], 1)

    def test_empty_restore_never_writes(self):
        with patch.object(backups, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.return_value = {"games": {}}
            with self.assertRaises(backups.EngineError):
                backups.restore(dict(id=3, game_type="native"), "Demo")
            api.run.assert_called_once()
            self.assertIn("--preview", api.run.call_args.args[0])
            api.rewrite.assert_not_called()


class PrefixTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES ('Demo','proton','a.exe')")
        self.con.commit()
        self.prefixes = self.root / "prefixes"
        self.prefixes.mkdir()
        profile.merge_save_config({"prefixes_path": str(self.prefixes)})
        self.game = dict(id=1, game_type="proton", name="Demo", prefix_owned=1)

    def test_legacy_recovery_prefers_exact_id_and_pins_across_rename(self):
        for name in ("Other@11", "Old_1", "Original@1"):
            (self.prefixes / name).mkdir()
        chosen = prefix.resolve_prefix(self.game)
        self.assertEqual(chosen, self.prefixes / "Original@1")
        stored, = self.con.execute("SELECT prefix_path FROM games WHERE id=1").fetchone()
        self.assertEqual(stored, str(chosen))
        chosen.rename(self.prefixes / "moved")
        self.assertEqual(prefix.resolve_prefix(dict(self.game, name="New", prefix_path=stored)), chosen)
        self.assertFalse(chosen.exists())

    def test_missing_custom_drive_aborts_without_creating_parent(self):
        missing = self.root / "unmounted" / "Game"
        path, error = prefix.prepare_prefix_for_run(dict(self.game, prefix_path=str(missing)))
        self.assertTrue(error)
        self.assertFalse(missing.parent.exists())

    def test_prefix_wipe_excludes_borrowed_shared_and_linked_prefixes(self):
        pfx = self.prefixes / "Demo@1"
        pfx.mkdir()
        (pfx / "drive_c").mkdir()
        (pfx / "system.reg").touch()
        game = dict(self.game, prefix_path=str(pfx))
        link = self.root / "alias"
        link.symlink_to(pfx)
        # Production rejects everything under /tmp. Isolate that one location
        # rule so the positive control actually exercises ownership checks.
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertEqual(removal._prefix_wipe_target(game), pfx)
            self.assertIsNone(removal._prefix_wipe_target(dict(game, prefix_owned=0)))
            self.assertIsNone(removal._prefix_wipe_target(dict(game, prefix_path=str(link))))
            self.assertIsNone(removal._prefix_wipe_target(dict(game, game_type="steam")))
            self.con.execute("INSERT INTO games(name,exe_path,is_tool,prefix_path) "
                             "VALUES ('Helper','tool.exe',1,?)", (str(link / "pfx"),))
            self.con.commit()
            self.assertIsNone(removal._prefix_wipe_target(game))

    def test_prefix_under_a_linked_folder_can_be_deleted(self):
        # ~/Games -> another drive: links ABOVE the prefix used to make every
        # removal keep everything. The prefix itself being a link still can't.
        drive = self.root / "drive"
        drive.mkdir()
        games = self.root / "Games"
        games.symlink_to(drive)
        pfx = games / "Demo@1"
        pfx.mkdir()
        (pfx / "drive_c").mkdir()
        (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n")
        game = dict(self.game, prefix_path=str(pfx))
        self.con.execute("UPDATE games SET prefix_path=? WHERE id=1", (str(pfx),))
        self.con.commit()
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertIsNotNone(removal._identity(pfx))
            self.assertTrue(removal._safe_prefix_folder(pfx, exclude_id=1))
            # Another entry claiming it by its real path still blocks it.
            self.con.execute("INSERT INTO games(name,game_type,exe_path,prefix_path) "
                             "VALUES ('Other','proton','b.exe',?)", (str(drive / "Demo@1"),))
            self.con.commit()
            self.assertFalse(removal._safe_prefix_folder(pfx, exclude_id=1))
            self.con.execute("DELETE FROM games WHERE name='Other'")
            self.con.commit()
            self.assertTrue(removal._rmtree_checked(pfx))
        self.assertFalse((drive / "Demo@1").exists())
        self.assertTrue(drive.is_dir())

    def test_use_old_can_trash_the_entrys_new_id_prefix(self):
        # Two Prefixes → Use Old: the entry now stores the old prefix, so its
        # '<slug>@<id>' folder is no longer its own and may go to the trash.
        new = self.prefixes / "Demo@1"
        old = self.prefixes / "Demo_old"
        for d in (new, old):
            d.mkdir()
            (d / "drive_c").mkdir()
            (d / "system.reg").touch()
        self.con.execute("UPDATE games SET prefix_path=? WHERE id=1", (str(old),))
        self.con.commit()
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertTrue(removal._safe_prefix_folder(new))
            self.assertFalse(removal._safe_prefix_folder(old))
            # Without a stored path the @<id> name still marks it as the entry's.
            self.con.execute("UPDATE games SET prefix_path='' WHERE id=1")
            self.con.commit()
            self.assertFalse(removal._safe_prefix_folder(new))

    def test_prefix_kept_says_which_check_stopped_it(self):
        pfx = self.prefixes / "Demo@1"
        pfx.mkdir()
        (pfx / "drive_c").mkdir()
        (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n")
        game = dict(self.game, prefix_path=str(pfx))
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            self.assertEqual(removal.prefix_wipe_check(game), (pfx, ""))
            self.assertIn("didn't create", removal.prefix_wipe_check(dict(game, prefix_owned=0))[1])
            self.con.execute("INSERT INTO history(name,game_type,exe_path,prefix_path,moved_at) "
                             "VALUES ('Old Demo','proton','a.exe',?,'2026')", (str(pfx),))
            self.con.commit()
            self.assertEqual(removal.prefix_wipe_check(game),
                             (None, "Old Demo (in History) uses this prefix too."))
            self.con.execute("DELETE FROM history")
            self.con.execute("INSERT INTO games(name,game_type,exe_path) VALUES "
                             "('Mod Tool','native',?)", (str(pfx / "drive_c" / "t.exe"),))
            self.con.commit()
            self.assertEqual(removal.prefix_wipe_check(game)[1],
                             "Mod Tool is installed inside this prefix.")
        missing = dict(game, prefix_path=str(self.prefixes / "gone"))
        self.assertIn("doesn't exist", removal.prefix_wipe_check(missing)[1])

    def test_owner_can_delete_a_borrowed_prefix_and_the_borrower_is_pointed_at_it(self):
        # RDR2 created the prefix, Rockstar Launcher borrowed it and is
        # installed inside. Each used to block the other: nobody could delete.
        pfx = self.prefixes / "Demo@1"
        (pfx / "drive_c").mkdir(parents=True)
        (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n")
        self.con.execute("UPDATE games SET prefix_path=?, prefix_owned=1 WHERE id=1", (str(pfx),))
        self.con.execute("INSERT INTO games(name,game_type,exe_path,is_tool,prefix_path,prefix_owned) "
                         "VALUES ('Rockstar Launcher','proton',?,1,?,0)",
                         (str(pfx / "drive_c" / "Launcher.exe"), str(pfx)))
        self.con.commit()
        owner = dict(self.game, prefix_path=str(pfx))
        tool = dict(id=2, name="Rockstar Launcher", game_type="proton", prefix_owned=0,
                    prefix_path=str(pfx))
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            plan = removal.prefix_delete_plan(owner)
            self.assertEqual((plan["pfx"], plan["sharers"]), (pfx, ["Rockstar Launcher"]))
            self.assertFalse(removal._safe_prefix_folder(pfx, 1))
            self.assertTrue(removal._safe_prefix_folder(pfx, 1, confirmed={2: "Rockstar Launcher"}))
            plan = removal.prefix_delete_plan(tool)
            self.assertIsNone(plan["pfx"])
            self.assertEqual(plan["owner"], "Demo")
            self.assertIn("right-click Demo", plan["why"])
            # Owner gone: the borrower may delete it itself.
            self.con.execute("DELETE FROM games WHERE id=1")
            self.con.commit()
            plan = removal.prefix_delete_plan(tool)
            self.assertEqual((plan["pfx"], plan["sharers"]), (pfx, []))
            # Other checks still hold with sharers allowed: a link is refused.
            link = self.root / "link"
            link.symlink_to(pfx)
            self.assertFalse(removal._safe_prefix_folder(link, 2, confirmed={2: "Rockstar Launcher"}))

    def test_legacy_backup_is_this_games_unless_another_entry_shares_its_title(self):
        from nago_launcher import saves_ui
        self.con.execute("UPDATE games SET ludusavi_title='Demo: Remastered', backup_key='1'")
        self.con.commit()
        game = dict(self.game, backup_key="1")
        title = "Demo: Remastered"
        v = [dict(name="b1", root="/old", legacy=True, title=title)]
        self.assertEqual(saves_ui.legacy_title_users(game, title), [])
        self.assertEqual(saves_ui._legacy_refusal(game, v), "")
        # Its own History record doesn't count; someone else's does.
        self.con.execute("INSERT INTO history(name,ludusavi_title,backup_key,moved_at) "
                         "VALUES ('Demo','Demo: Remastered','1','2026')")
        self.con.execute("INSERT INTO games(name,game_type,exe_path) "
                         "VALUES ('Demo_ Remastered','proton','b.exe')")   # same folder name
        self.con.commit()
        self.assertEqual(saves_ui.legacy_title_users(game, title), ["Demo_ Remastered"])
        self.assertIn("Demo_ Remastered also matches", saves_ui._legacy_refusal(game, v))
        self.assertEqual(saves_ui._legacy_refusal(game, v, root="/elsewhere"), "")

    def test_install_deletion_rejects_other_entries_and_sibling_path_prefixes(self):
        folder = self.root / "Game"
        folder.mkdir()
        game = dict(self.game, install_dir=str(folder), exe_path=str(folder / "game.exe"))
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            sibling = dict(install_dir=str(self.root / "Game2"))
            self.assertEqual(removal._install_delete_target(game, [sibling]), (folder, ""))
            for key in ("exe_path", "prefix_path", "install_dir"):
                target, reason = removal._install_delete_target(game, [{key: str(folder / "Other")}])
                self.assertIsNone(target)
                self.assertTrue(reason)
            outside = dict(game, exe_path=str(self.root / "Game2" / "game.exe"))
            self.assertIsNone(removal._install_delete_target(outside, [])[0])

    def test_install_deletion_allows_own_subfolder_of_another_entry(self):
        # A mod manager in its own subfolder of the game: deletable, but only
        # via the Trash, and never when it holds the game's exe or prefix.
        parent = self.root / "Game"
        tool = parent / "ModManager"
        tool.mkdir(parents=True)
        entry = dict(self.game, install_dir=str(tool), exe_path=str(tool / "mm.exe"))
        owner = dict(name="Game", install_dir=str(parent), exe_path=str(parent / "game.exe"))
        with patch.object(removal, "_unsafe_delete_target", return_value=""):
            with patch.object(removal, "_can_trash", return_value=True):
                self.assertEqual(removal._install_delete_target(entry, [owner]), (tool, ""))
                self.assertEqual(removal._inside_entry_folder(tool, [owner]), "Game")
                self.assertEqual(removal._inside_entry_folder(parent, [owner]), "")
                for k, v in (("exe_path", tool / "game.exe"), ("prefix_path", tool / "pfx")):
                    target, reason = removal._install_delete_target(
                        entry, [dict(owner, **{k: str(v)})])
                    self.assertIsNone(target)
                    self.assertIn("holds files of Game", reason)
            with patch.object(removal, "_can_trash", return_value=False):
                target, reason = removal._install_delete_target(entry, [owner])
                self.assertIsNone(target)
                self.assertIn("can't go to Trash", reason)
