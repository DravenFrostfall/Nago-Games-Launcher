import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from nago_launcher import crash_hints
from nago_launcher.crash_hints import crash_hint

WINEDMO = (b"ntsync: up and running.\n"
           b"wine: Call from 00006FFFFFBAD927 to unimplemented function "
           b"winedmo.dll.winedmo_create_video_decoder, aborting\n")


class CrashHintTests(unittest.TestCase):
    def log(self, data: bytes) -> Path:
        d = Path(tempfile.mkdtemp())
        p = d / "game.log"
        p.write_bytes(data)
        return p

    def test_winedmo_crash_points_at_force_gstreamer(self):
        game = dict(game_type="proton", video_decode_mode="default")
        self.assertIn("Force GStreamer", crash_hint(self.log(WINEDMO), game))
        self.assertIn("Force GStreamer", crash_hint(self.log(WINEDMO), dict(game, game_type="gog")))

    def test_no_hint_when_it_cant_help_or_doesnt_apply(self):
        self.assertEqual(crash_hint(self.log(WINEDMO), dict(game_type="proton",
                                                            video_decode_mode="winegstreamer")), "")
        self.assertEqual(crash_hint(self.log(WINEDMO), dict(game_type="native")), "")
        self.assertEqual(crash_hint(self.log(b"Exit code 0\n"), dict(game_type="proton")), "")
        self.assertEqual(crash_hint(Path("/nonexistent/x.log"), dict(game_type="proton")), "")

    def test_no_hint_on_a_build_without_gstreamer(self):
        with patch.object(crash_hints, "reads_gstreamer", return_value=False):
            self.assertEqual(crash_hint(self.log(WINEDMO), dict(game_type="proton")), "")

    def test_reads_the_end_of_a_long_log(self):
        big = b"x" * (2 * 1024 * 1024) + b"\n" + WINEDMO
        self.assertIn("Force GStreamer", crash_hint(self.log(big), dict(game_type="proton")))
