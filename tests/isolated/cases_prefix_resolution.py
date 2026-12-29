"""Launch, discovery and restore must agree before the first launch pins a row."""
from pathlib import Path
from unittest.mock import patch

from nago_launcher import backup_engine as engine, config, db, launch_build, prefix, saves, saves_ui
from nago_launcher.runners import LaunchAbort, Runner
from profile_case import ProfileCase


class PrefixResolutionTests(ProfileCase):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.con = self.connect()
        self.con.execute("INSERT INTO games(name, game_type, exe_path) VALUES ('Renamed','proton',?)",
                         (str(self.root / "demo.exe"),))
        self.con.commit()
        self.game = db.db_get_game(1)
        self.folder = self.root / "prefixes"
        self.folder.mkdir()
        config.merge_save_config({"prefixes_path": str(self.folder)})
        self.replace(engine, "GAME_BACKUPS", self.root / "backups")

    def launch(self, game, runner="umu"):
        plan = launch_build.LaunchPlan(game, {}, Runner(runner, runner), [], {}, {}, False)
        launch_build._windows_command(None, plan)
        return Path(plan.env["WINEPREFIX"])

    def assert_saves(self, game, expected):
        before = game.copy()
        self.assertEqual(saves.ludusavi_roots_for_game(game)[0],
                         {"store": "otherWine", "path": str(expected)})
        globs = saves._renpy_save_globs(game)
        self.assertEqual(len(globs), 2)
        for pattern in globs:
            self.assertTrue(pattern.startswith(str(expected / "drive_c") + "/"))
        self.assertEqual(engine._prefix_now(game), str(expected))
        self.assertEqual(before, game)

    def test_renamed_legacy_before_and_after_launch(self):
        old = self.folder / "Original_1"
        (old / "drive_c").mkdir(parents=True)
        self.assert_saves(self.game, old)
        self.assertFalse(db.db_get_game(1)["prefix_path"])
        self.assertEqual(self.launch(self.game), old)
        self.assertEqual(db.db_get_game(1)["prefix_path"], str(old))
        self.assert_saves(db.db_get_game(1), old)
        self.assertFalse((self.folder / "Renamed@1").exists())

    def test_gog_restore_redirects_into_existing_id_match(self):
        old = self.folder / "Original@1"
        (old / "drive_c").mkdir(parents=True)
        game = dict(self.game, game_type="gog")
        self.assert_saves(game, old)
        saved = old / "drive_c" / "only.save"
        saved.write_text("live")
        data = {"games": {"Demo": {"files": {"/previous/drive_c/only.save": {}}}}}
        with patch.object(engine, "_Session") as session:
            api = session.return_value.__enter__.return_value
            live = {"games": {"Demo": {"files": {str(saved): {}}}}}
            api.run.side_effect = lambda args, **kw: live if args[0] == "backup" else data
            plan = engine.restore_plan(game, "Demo")
            self.assertEqual(plan["files"], [str(saved)])
            self.assertEqual(plan["overwrite"], 1)
            engine.restore(game, "Demo", approved=plan)
            api.rewrite.assert_called_once_with(redirects=[{"source": "/previous", "target": str(old)}])
        self.assertFalse(db.db_get_game(1)["prefix_path"])

    def test_offline_pin_never_falls_back_to_another_prefix(self):
        (self.folder / "Renamed@1" / "drive_c").mkdir(parents=True)
        offline = self.root / "offline" / "shared"
        game = dict(self.game, prefix_path=str(offline), prefix_owned=0)
        self.assert_saves(game, offline)
        with self.assertRaises(LaunchAbort):
            self.launch(game)
        with patch.object(engine, "_Session") as session:
            api = session.return_value.__enter__.return_value
            api.run.return_value = {"games": {"Demo": {"files": {"/old/drive_c/save": {}}}}}
            for operation in (engine.backup, engine.restore_plan, engine.restore):
                with self.subTest(operation=operation.__name__), self.assertRaises(engine.EngineError):
                    operation(game, "Demo")
            self.assertFalse(any("--force" in c.args[0] for c in api.run.call_args_list))
        self.assertFalse(offline.parent.exists())

    def test_unavailable_root_does_not_pin_a_guess(self):
        self.folder.rmdir()
        with self.assertRaises(LaunchAbort):
            self.launch(self.game)
        self.assertFalse(db.db_get_game(1)["prefix_path"])
        old = self.folder / "Original_1"
        (old / "drive_c").mkdir(parents=True)
        self.assertEqual(self.launch(self.game), old)

    def test_new_entry_discovery_has_no_side_effects(self):
        target = self.folder / "Renamed@1"
        self.assert_saves(self.game, target)
        self.assertFalse(target.exists())
        self.assertFalse(db.db_get_game(1)["prefix_path"])

    def test_umu_self_link_real_nested_and_explicit_pfx(self):
        base = self.root / "shared"
        (base / "drive_c").mkdir(parents=True)
        (base / "pfx").symlink_to(".")
        game = dict(self.game, prefix_path=str(base), prefix_owned=0)
        self.assert_saves(game, base)
        self.assertEqual(self.launch(game), base)
        nested = self.root / "nested" / "pfx"
        (nested / "drive_c").mkdir(parents=True)
        self.assert_saves(dict(game, prefix_path=str(nested.parent)), nested)
        self.assert_saves(dict(game, prefix_path=str(nested)), nested)
        (nested / "drive_c").rmdir()
        self.assert_saves(dict(game, prefix_path=str(nested)), nested)
        self.assert_saves(dict(game, prefix_path=str(nested.parent)), nested.parent)

    def test_explicit_wine_path_without_id_and_unresolved_entry(self):
        path = self.root / "chosen"
        (path / "drive_c").mkdir(parents=True)
        game = dict(self.game, id=None, prefix_path=str(path))
        self.assert_saves(game, path)
        self.assertEqual(self.launch(game, "wine"), path)
        game["prefix_path"] = ""
        self.assertEqual(saves.ludusavi_roots_for_game(game), [])
        self.assertEqual(saves._renpy_save_globs(game), [])
        self.assertEqual(engine._prefix_now(game), "")
        with self.assertRaises(engine.EngineError):
            engine._plan_from(game, {"games": {"Demo": {"files": {"/old/drive_c/save": {}}}}})

    def test_steam_and_native_do_not_search_nago_prefixes(self):
        with patch.object(prefix, "find_prefix_by_id") as lookup:
            native = dict(self.game, game_type="native")
            self.assertEqual(engine._prefix_now(native), "")
            steam = dict(self.game, game_type="steam", exe_path="123")
            with patch.object(engine, "resolve_steam_prefix", return_value=self.root / "pfx") as resolve:
                self.assertEqual(engine._prefix_now(steam), str(self.root / "pfx"))
                resolve.assert_called_once_with("123")
            lookup.assert_not_called()

    def test_offline_custom_restore_guards_only_prefix_destinations(self):
        base = self.root / "offline" / "shared"
        game = dict(self.game, prefix_path=str(base))
        live = self.root / "save.dat"
        live.write_text("original")
        saves_ui.raw_backup(game, [live])
        live.write_text("new")
        with self.assertRaisesRegex(ValueError, "isn't available"):
            saves_ui.raw_restore(game, [base / "drive_c" / live.name])
        self.assertFalse(base.parent.exists())
        saves_ui.raw_restore(game, [live])
        self.assertEqual(live.read_text(), "original")

    def test_automatic_backup_uses_one_read_only_lookup_for_renpy_and_ludusavi(self):
        base = self.folder / "Original_1"
        (base / "drive_c").mkdir(parents=True)
        self.replace(engine, "_ensure_manifest")
        self.replace(engine, "_detect_renpy", return_value=True)
        self.replace(engine, "_MANIFEST", self.root / "manifest.yaml")
        self.replace(engine, "_SESSIONS", self.root / "sessions")
        def run(session, *args, **kwargs):
            yaml = (session.dir / "config.yaml").read_text()
            self.assertIn(f'path: "{base}"', yaml)
            self.assertIn(f'{base}/drive_c/users/*/AppData/Roaming/RenPy/', yaml)
            return {"games": {}}
        with patch.object(engine._Session, "run", run), patch.object(
                prefix, "find_prefix_by_id", wraps=prefix.find_prefix_by_id) as lookup:
            engine.backup(self.game, "Renamed", "auto")
            lookup.assert_called_once_with(1)
        self.assertFalse(db.db_get_game(1)["prefix_path"])
