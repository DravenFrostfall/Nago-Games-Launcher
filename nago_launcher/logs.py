"""_NAGOLog (in-app session/launch/comet/proton logs) and the Qt signal bridges that feed it from worker threads."""

import collections
import datetime
import sys
import re

from PyQt6.QtCore import pyqtSignal, QObject

from .common import _fmt_stamp


# ── NAGO Logger ────────────────────────────────────────────────────────────────
# Global in-memory log store. Two sections: session (startup) and last launch.
# Written once at startup for session info, overwritten on every game launch.

_SENSITIVE = re.compile(r"token|password|passwd|secret|api[_-]?key|credential|cookie|authorization|private[_-]?key", re.I)


# Web errors quote the whole address, so a failed Steam request used to put the
# player's API key in logs they may share.
_URL_SECRET = re.compile(r"([?&](?:key|api_?key|steamid|code|client_secret|[a-z_]*token)=)"
                         r"[^&\s'\")]+", re.I)


def redact_urls(text: str) -> str:
    return _URL_SECRET.sub(r"\1[redacted]", text)


def log_env(key, value):
    """Mask common credential names in diagnostics only."""
    return f"{key}={'[redacted]' if _SENSITIVE.search(key) else value}"


def log_command(cmd):
    parts = []
    hide_next = False
    for arg in map(str, cmd):
        key, sep, _ = arg.partition("=")
        if hide_next:
            parts.append("[redacted]")
            hide_next = False
        elif (sep or key.startswith("-")) and _SENSITIVE.search(key):
            parts.append(key + "=[redacted]" if sep else key)
            hide_next = not sep
        else:
            parts.append(arg)
    return " ".join(parts)


class _NAGOLog:
    """Singleton in-memory log store shared across the app."""
    _session_lines:    "collections.deque[str]" = None   # initialised below
    _launch_lines:     "collections.deque[str]" = None
    _comet_lines:      "collections.deque[str]" = None
    # Winetricks and Run in Prefix in the order they happened — the logs
    # drawer's Proton tab. Each run already opens with its own banner.
    _proton_lines:     "collections.deque[str]" = None
    # Names in the launched game's folder that differ only by case
    # (case_clash.py). Filled by a background check after the launch starts;
    # its own block in the Game tab, shown only when there is something.
    _dupe_lines: list = []
    _dupe_count: int = 0
    launch_generation = 0  # shared by the Library and Utilities grids

    @classmethod
    def _ts(cls) -> str:
        return _fmt_stamp(datetime.datetime.now())

    @classmethod
    def session(cls, line: str):
        stamped = f"[{cls._ts()}]  {redact_urls(line)}"
        cls._session_lines.append(stamped)
        if "[warn]" in line:
            print(stamped, file=sys.stderr)

    @classmethod
    def launch(cls, line: str):
        cls._launch_lines.append(f"[{cls._ts()}]  {redact_urls(line)}")

    @classmethod
    def winetricks(cls, line: str):
        stamped = f"[{cls._ts()}]  {line}"
        cls._proton_lines.append(stamped)

    @classmethod
    def prefix_run(cls, line: str):
        cls._proton_lines.append(line)

    @classmethod
    def comet(cls, line: str):
        """comet's own stderr. Unstamped — comet timestamps its own lines."""
        cls._comet_lines.append(line)

    @classmethod
    def clear_launch(cls):
        cls.launch_generation += 1
        cls._launch_lines.clear()
        cls._dupe_lines = []
        cls._dupe_count = 0

    @classmethod
    def set_dupes(cls, count: int, lines: list):
        cls._dupe_count = count
        cls._dupe_lines = list(lines)

    @classmethod
    def clear_comet(cls):
        cls._comet_lines.clear()

    @classmethod
    def clear_proton(cls):
        cls._proton_lines.clear()

    @classmethod
    def proton_text(cls) -> str:
        return ("\n".join(cls._proton_lines) if cls._proton_lines
                else "(no Winetricks or Run in Prefix run yet)")

    @classmethod
    def session_text(cls) -> str:
        return "\n".join(cls._session_lines) if cls._session_lines else "(no session data yet)"

    @classmethod
    def launch_text(cls) -> str:
        return "\n".join(cls._launch_lines) if cls._launch_lines else "(no launch recorded yet)"

    @classmethod
    def comet_text(cls) -> str:
        return "\n".join(cls._comet_lines) if cls._comet_lines else "(comet has not run this session)"


# Initialise deques after class definition so maxlen cap is always enforced.
_NAGOLog._session_lines    = collections.deque(maxlen=2000)
_NAGOLog._launch_lines     = collections.deque(maxlen=2000)
_NAGOLog._comet_lines      = collections.deque(maxlen=2000)
_NAGOLog._proton_lines     = collections.deque(maxlen=7000)


# ── Module-level signal bridge ─────────────────────────────────────────────────
# Allows background workers (e.g. _RunInPrefixWorker inside GameDialog) to push
# log lines to LogsPage without holding a direct widget reference.
class _PrefixRunBridge(QObject):
    line_ready = pyqtSignal(str)   # emitted per stdout/stderr line

_prefix_run_bridge = _PrefixRunBridge()


class _WinetricksBridge(QObject):
    line_ready = pyqtSignal(str)   # emitted per stdout/stderr line

_winetricks_bridge = _WinetricksBridge()
