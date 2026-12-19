"""Launch preparation with disposable Wine and GOG data. No network or runners."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from nago_launcher import display, gog, launch, prefix


class LaunchPrepTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for mock in (patch.object(gog, "COMET_CREDS", self.root / "credentials.json"),
                     patch.object(gog, "_requests", side_effect=AssertionError("network"))):
            mock.start()
            self.addCleanup(mock.stop)

    def test_prefix_key_boundaries_and_empty_or_unreadable_environments(self):
        procs = []
        for pid, raw in enumerate([
            b"WINEPREFIX=/first\0OTHER=1", b"OTHER=WINEPREFIX=/ignore\0WINEPREFIX=/second",
            b"XWINEPREFIX=/ignore\0", b"WINEPREFIX=\0WINEPREFIX=/ignore",
            b"A=1\0WINEPREFIX=/third\xff\0B=1", b"WINEPREFIX=/skip", None
        ]):
            proc = self.root / str(pid)
            procs.append(proc)
            proc.mkdir()
            if raw is not None:
                (proc / "environ").write_bytes(raw)
        with patch.object(Path, "iterdir", return_value=iter(procs)):
            found = list(prefix.iter_wine_prefixes(skip_pid="5"))
        self.assertEqual(found, [(procs[0], "/first"), (procs[1], "/second"),
                                 (procs[4], os.fsdecode(b"/third\xff"))])

    def test_duplicate_case_directories_and_no_stale_store_list(self):
        drive = self.root / "drive_c"
        (drive / "program files" / "Rockstar Games" / "Launcher").mkdir(parents=True)
        (drive / "Program Files" / "Electronic Arts").mkdir(parents=True)
        with patch.object(os, "listdir", wraps=os.listdir) as ls:
            labels = [label for label, _ in prefix.mangohud_launchers_in_prefix(str(self.root))]
        self.assertEqual(labels, ["Rockstar", "EA", "web views"])
        listed = [call.args[0] for call in ls.call_args_list]
        self.assertEqual(len(listed), len(set(listed)))
        (drive / "PROGRAM FILES (X86)" / "gog galaxy").mkdir(parents=True)
        self.assertIn("GOG", dict(prefix.mangohud_launchers_in_prefix(str(self.root))))

    def test_desktop_skips_irrelevant_path_searches(self):
        for desktop, tool in (("KDE", "kscreen-doctor"), ("GNOME", "gdctl"), ("other", "kscreen-doctor")):
            with patch.dict(os.environ, XDG_CURRENT_DESKTOP=desktop), patch("shutil.which", return_value="/tool") as which:
                self.assertEqual(display._hdr_tool_choice(), (tool == "kscreen-doctor", tool == "gdctl"))
                which.assert_called_once_with(tool)

    def test_cached_hdr_and_fresh_login_need_no_thread_pool(self):
        gog._gog_write_creds({"refresh_token": "fixture", "expires_in": 3600})
        game = dict(game_type="gog", use_comet=1, gamescope_enabled=1, hdr_enabled=1,
                    prefix_path=str(self.root))
        for supported in (False, True):
            with (patch.object(launch, "COMET_BIN", self.root),
                  patch.object(display, "_GAMESCOPE_HDR_SUPPORT_CACHE", supported),
                  patch.object(launch, "_gamescope_resolution", return_value=(1920, 1080, 60)),
                  patch.object(launch, "_hdr_tool_choice", return_value=(False, False)),
                  patch("shutil.which", return_value="/gamescope"),
                  patch.object(launch, "spawn_comet", return_value=(None, "")) as spawn,
                  patch("concurrent.futures.ThreadPoolExecutor") as pool):
                worker = launch._LaunchPrepWorker(game, {"comet_username": "fixture"})
                result = []
                worker.ready.connect(result.append)
                worker.run()
                pool.assert_not_called()
                spawn.assert_called_once()
                self.assertEqual(result[0]["gamescope_hdr_ok"], supported)
                self.assertFalse(result[0]["warnings"])

    def test_concurrent_launches_share_successful_refresh(self):
        gog._gog_write_creds({"refresh_token": "old", "expires_in": 1})
        self.assertTrue(gog.gog_refresh_due())
        started, release = threading.Event(), threading.Event()

        def request(**kwargs):
            started.set()
            self.assertTrue(release.wait(3))
            return {"refresh_token": "new", "expires_in": 3600}

        with patch.object(gog, "_gog_token_request", side_effect=request) as refresh, ThreadPoolExecutor(2) as pool:
            first = pool.submit(gog.gog_tokens)
            self.assertTrue(started.wait(3))
            second = pool.submit(gog.gog_tokens)
            release.set()
            self.assertEqual(first.result(), second.result())
            refresh.assert_called_once()
        self.assertFalse(gog.gog_refresh_due())

    def test_refresh_cannot_undo_sign_out_or_replace_new_login(self):
        for switch in (False, True):
            gog._gog_write_creds({"refresh_token": "old", "expires_in": 1})

            def change_login(**kwargs):
                gog.gog_logout()
                if switch:
                    gog._gog_write_creds({"refresh_token": "different"})
                return {"refresh_token": "late"}

            with patch.object(gog, "_gog_token_request", side_effect=change_login):
                self.assertIsNone(gog.gog_tokens())
            self.assertEqual(gog.gog_is_logged_in(), switch)
            if switch:
                self.assertEqual(gog.gog_tokens()["refresh_token"], "different")

    def test_port_taken_during_refresh_prevents_duplicate_spawn(self):
        gog._gog_write_creds({"refresh_token": "old", "expires_in": 1})
        fresh = {"refresh_token": "new", "access_token": "access", "user_id": "id"}
        with (patch.object(gog, "COMET_BIN", self.root),
              patch.object(gog, "comet_port_in_use", side_effect=[False, True]),
              patch.object(gog, "_gog_token_request", return_value=fresh),
              patch.object(gog.subprocess, "Popen") as start):
            self.assertEqual(gog.spawn_comet({"comet_username": "player"}), (None, ""))
            start.assert_not_called()
