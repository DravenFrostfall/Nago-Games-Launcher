"""Known crash lines in a game's log, and the setting that fixes each.

Checked when a Proton/GOG game exits (lifecycle.monitor._finish_game), so a
crash with a known cure says so in the status bar instead of only in the log.
Add a hint only for a line that names one cause and a setting that fixes it.
"""

import re
from pathlib import Path

from .proton_features import reads_gstreamer
from .runners import configured_proton
from .tools import local_proton_build


def _gstreamer_could_help(game: dict) -> bool:
    """Not on already, and this game's Proton has the switch (GE-Proton 11
    dropped GStreamer)."""
    return ((game.get("video_decode_mode") or "default") != "winegstreamer"
            and reads_gstreamer(local_proton_build(configured_proton(game, None))) is not False)


# Only the end of the log is read: the crash is the last thing Wine prints,
# and a long session's log can run to hundreds of MB.
_TAIL_BYTES = 256 * 1024

# (pattern, applies(game) -> bool, status-bar text)
_HINTS = (
    # Proton-CachyOS after a switch from another build (seen with Red Dead
    # Redemption 2 coming from GE-Proton): a video DLL calls a winedmo function
    # this build's winedmo doesn't have, and Wine aborts as the intro plays.
    # GStreamer playback skips winedmo.
    (re.compile(rb"unimplemented function winedmo\.dll\."),
     _gstreamer_could_help,
     "Video playback crash. Try Edit → Proton → Force GStreamer."),
)


def crash_hint(log_path, game: dict) -> str:
    """The status-bar hint for the crash in this log, or ''."""
    if (game.get("game_type") or "") not in ("proton", "gog"):
        return ""
    try:
        with open(Path(log_path), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - _TAIL_BYTES))
            tail = f.read()
    except OSError:
        return ""
    for pattern, applies, text in _HINTS:
        if pattern.search(tail) and applies(game):
            return text
    return ""
