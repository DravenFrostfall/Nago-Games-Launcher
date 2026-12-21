"""Count operations rather than relying on machine-specific timing thresholds."""
import os
from pathlib import Path
import subprocess
import threading
import time
from unittest.mock import patch

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QComboBox

from nago_launcher import config, db, launch, prefix_install, removal, saves
from nago_launcher.game_editor.prefix_tools import PrefixTools
from profile_case import DesktopCase


class PrefixPerformanceTests(DesktopCase):
    def setUp(self):
        super().setUp()
        self.con = self.connect()
        self.folder = self.root / "prefixes"
        self.folder.mkdir()
        config.merge_save_config({"prefixes_path": str(self.folder)})
        self.ui = PrefixTools()
        self.ui.game = {}
        self.ui._prefix_combo = QComboBox()

    def add(self, name, pin="", kind="proton", exe="", tool=0, owned=1):
        self.con.execute("""INSERT INTO games(name, prefix_path, game_type, exe_path,
                         is_tool, prefix_owned) VALUES (?,?,?,?,?,?)""",
                         (name, str(pin), kind, exe, tool, owned))
        self.con.commit()

    def test_one_dropdown_query_scan_and_steam_parse(self):
        for i in range(1, 41):
            self.add(f"Game {i:02}")
            (self.folder / f"Original_{i}").mkdir()
        preferred = self.folder / "Updated@1"
        preferred.mkdir()
        self.add("Owner", self.root / "offline", tool=1)
        self.add("Borrower", preferred, tool=1, owned=0)
        for appid in ("123", "456"):
            self.add("Steam " + appid, kind="steam", exe=appid)
        libs = [(str(self.root), set()), (str(self.folder), {"123"})]
        for base, _ in libs:
            (Path(base) / "steamapps/compatdata/123/pfx").mkdir(parents=True)
        with (patch.object(db.sqlite3, "connect", wraps=db.sqlite3.connect) as connections,
              patch.object(os, "scandir", wraps=os.scandir) as scans,
              patch.object(saves, "_ludusavi_steam_root", return_value=str(self.root)),
              patch.object(saves, "_parse_steam_libraryfolders", return_value=libs) as parse):
            self.ui._populate_prefix_combo()
            self.assertEqual(connections.call_count, 1)
            scans.assert_called_once_with(self.folder)
            parse.assert_called_once()
        combo = self.ui._prefix_combo
        self.assertEqual(combo.itemData(combo.findText("Game 01")), str(preferred))
        self.assertEqual(combo.itemData(combo.findText("Game 40")), str(self.folder / "Original_40"))
        self.assertEqual(combo.findText("Borrower"), -1)
        self.assertEqual(self.ui._prefix_row_by_path[str(self.root / "offline")], 41)
        self.assertEqual(combo.itemData(combo.findText("Steam 123 (123)")),
                         str(self.folder / "steamapps/compatdata/123/pfx"))
        self.assertEqual(combo.findText("Steam 456 (456)"), -1)
        self.assertEqual(self.con.execute("SELECT prefix_path FROM games WHERE id=1").fetchone(), ("",))

    def test_pinned_dropdown_no_scan_or_path_resolution(self):
        pin = self.root / "unmounted" / "Game"
        self.add("Game", pin)
        self.ui.game = dict(id=2, prefix_owned=0, prefix_path=str(pin))
        with (patch.object(os, "scandir") as scan, patch.object(Path, "resolve") as resolve,
              patch.object(saves, "_ludusavi_steam_root") as steam):
            self.ui._populate_prefix_combo()
            scan.assert_not_called()
            resolve.assert_not_called()
            steam.assert_not_called()
        self.assertEqual(self.ui._prefix_combo.currentData(), str(pin))

    def test_ambiguous_snapshot_expires_on_reopen(self):
        self.add("Game")
        one = self.folder / "A@1"
        two = self.folder / "B@1"
        one.mkdir()
        two.mkdir()
        self.ui._populate_prefix_combo()
        self.assertEqual(self.ui._prefix_combo.findText("Game"), -1)
        two.rmdir()
        self.ui._populate_prefix_combo()
        self.assertIn(str(one), self.ui._prefix_row_by_path)

    def test_borrower_plan_shares_one_snapshot_but_rechecks_before_trash(self):
        folder = self.folder / "shared"
        (folder / "drive_c").mkdir(parents=True)
        (folder / "system.reg").touch()
        self.add("Tool", folder, tool=1, owned=0)
        for i in range(10):
            self.add(str(i))
        game = db.db_get_game(1)
        with (patch.object(removal, "_unsafe_delete_target", return_value=""),
              patch.object(removal, "db_con", wraps=db.db_con) as reads,
              patch.object(os, "scandir", wraps=os.scandir) as scans):
            self.assertEqual(removal.prefix_delete_plan(game)["pfx"], folder)
            self.assertEqual(reads.call_count, 1)
            scans.assert_called_once_with(self.folder)
            self.add("Owner", folder)
            self.assertEqual(removal.prefix_delete_plan(game)["owner"], "Owner")
            self.assertEqual(reads.call_count, 2)

    def test_statistics_deduplicate_shared_aliases_nested_pfx_and_history(self):
        parent = self.folder / "Game@1"
        child = parent / "pfx"
        child.mkdir(parents=True)
        alias = self.root / "link"
        alias.symlink_to(child)
        self.add("Game", parent)
        self.add("Alias", alias)
        self.add("Shared", child)
        self.add("Offline", self.root / "missing")
        pending = prefix_install.create_pending_prefix("Demo")
        external = self.root / "external"
        external.mkdir()
        self.con.execute("INSERT INTO history(name,prefix_path,moved_at) VALUES ('Old',?,'2026')",
                         (str(external),))
        self.con.commit()
        stats = launch.PrefixStats()
        stats._on_listed(stats._collect_dirs())
        self.assertEqual(stats._dirs, {str(p) for p in (parent, pending, external)})
        stats._on_measured({str(parent): 1234})
        self.assertEqual(stats.size_of(alias), 1234)
        self.assertEqual(stats.size_of(child), 1234)

    def test_delayed_measurement_reuses_worker_scan_and_real_du(self):
        folder = self.folder / "Game\nName@3"
        (folder / "drive_c").mkdir(parents=True)
        (folder / "system.reg").touch()
        (folder / "data").write_bytes(b"x" * 8192)
        stats = launch.PrefixStats()
        caller = threading.get_ident()
        threads = []
        collect = stats._collect_dirs

        def discover():
            threads.append(threading.get_ident())
            return collect()

        def wait_until(done):
            deadline = time.monotonic() + 4
            while not done() and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(done())

        with (patch.object(stats, "_collect_dirs", discover),
              patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})):
            stats.refresh_list(measure=False)
            wait_until(lambda: not stats._scanning)
            self.assertIsNone(stats.size_of(folder))
            stats.start_measuring()
            wait_until(lambda: not stats._active)
            self.assertGreater(stats.size_of(folder), 0)
            stats.remeasure(str(folder))
            wait_until(lambda: not stats._active)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], caller)

    def test_overlapping_refreshes_and_exit_measurements_are_coalesced(self):
        stats = launch.PrefixStats()
        with patch.object(threading, "Thread") as worker:
            for _ in range(4):
                stats.refresh_list()
            self.assertEqual(worker.call_count, 1)
            stats._on_listed({"old": "old"})
            self.assertFalse(stats._dirs)
            stats._on_listed({"new": "new"})
            self.assertEqual(worker.call_count, 3)
            stats.remeasure("new")
            stats.remeasure("new")
            stats._on_measured({"new": 123})
            self.assertEqual(worker.call_count, 4)
            stats._on_listed({})
            stats._on_measured({"new": 234})
            self.assertIsNone(stats.size_of("new"))
            self.assertEqual(stats.summary(), "no prefixes")

    def test_failed_measurement_does_not_report_zero(self):
        stats = launch.PrefixStats()
        stats._on_listed({"folder": "folder"})
        with patch.object(subprocess, "run", side_effect=FileNotFoundError):
            stats._run_du(["folder"])
        self.assertIn("unavailable", stats.summary())
        with patch.object(threading, "Thread") as worker:
            stats.start_measuring()
            worker.assert_called_once()

    def test_stats_ignore_unrelated_folders_and_never_walk_the_whole_root(self):
        (self.folder / "Downloads").mkdir()
        (self.folder / "unrelated@34").mkdir()
        wine = self.folder / "unclaimed"
        (wine / "pfx/drive_c").mkdir(parents=True)
        (wine / "pfx/system.reg").touch()
        self.add("Root", self.folder)
        self.add("Home", Path.home())
        stats = launch.PrefixStats()
        stats._on_listed(stats._collect_dirs())
        self.assertEqual(stats._dirs, {str(wine)})

    def test_partial_disk_usage_is_not_a_verified_size(self):
        stats = launch.PrefixStats()
        stats._on_listed({"folder": "folder"})
        partial = subprocess.CompletedProcess([], 1, b"1024\tfolder\0", b"permission denied")
        with patch.object(subprocess, "run", return_value=partial):
            stats._run_du(["folder"])
        self.assertIsNone(stats.size_of("folder"))
        self.assertIn("unavailable", stats.summary())

    def test_live_status_follows_creation_growth_and_trash_without_polling(self):
        stats = launch.PrefixStats()
        stats._debounce.setInterval(40)
        updates = []
        stats.updated.connect(lambda: updates.append(stats.summary()))

        def wait_until(done):
            deadline = time.monotonic() + 4
            while not done() and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(done(), updates)

        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            stats.refresh_list()
            wait_until(lambda: updates == ["no prefixes"])
            pfx = self.folder / "New@4"
            drive = pfx / "drive_c"
            drive.mkdir(parents=True)
            (pfx / "system.reg").touch()
            wait_until(lambda: stats.size_of(pfx) is not None)
            old = stats.size_of(pfx)
            self.assertIn("1 prefix ·", updates[-1])
            (drive / "new.bin").write_bytes(b"x" * 131072)
            wait_until(lambda: (stats.size_of(pfx) or 0) > old)
            pfx.rename(self.root / "Trash")
            wait_until(lambda: updates[-1] == "no prefixes")
            self.assertIsNone(stats.size_of(pfx))
            self.assertFalse(stats._debounce.isActive())

    def test_replaced_prefix_rejects_old_scan_and_only_remeasures_dirty_folder(self):
        stats = launch.PrefixStats()
        aliases = {"old": "old", "kept": "kept"}
        stats._on_listed(aliases)
        stats._on_measured({"old": 100, "kept": 200})
        with patch.object(threading, "Thread") as worker:
            stats.remeasure("old")
            stats._on_listed({"kept": "kept"})
            stats._on_listed(aliases)
            stats._on_measured({"old": 500})
            self.assertIsNone(stats.size_of("old"))
            self.assertEqual(stats.size_of("kept"), 200)
            self.assertEqual(worker.call_args.kwargs["args"], (["old"],))
            stats._on_measured({"old": 40})
            self.assertEqual(stats.size_of("old"), 40)

    def test_removal_during_failed_batch_retries_survivors_once(self):
        stats = launch.PrefixStats()
        with patch.object(threading, "Thread") as worker:
            stats._on_listed({"old": "old", "kept": "kept"})
            stats.start_measuring()
            stats._on_listed({"kept": "kept"})
            stats._on_measured({"old": None, "kept": None})
            self.assertEqual(worker.call_args.kwargs["args"], (["kept"],))
            stats._on_measured({"kept": None})
            self.assertEqual(worker.call_count, 2)
            self.assertIn("unavailable", stats.summary())
