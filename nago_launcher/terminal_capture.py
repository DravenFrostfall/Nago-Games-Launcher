"""Everything NAGO and the programs it starts would print to a terminal, also
shown in the logs drawer's Terminal tab.

Captured at the file-descriptor level: NAGO's own prints, Python tracebacks
and warnings, Qt's messages, library/driver lines in NAGO's process, and the
output of every program NAGO starts (HDR switching, your pre-launch and
post-exit commands, Wine registry runs, ...). Output that has its own tab
never reaches here: a game's goes to its log file (Game tab), Winetricks and
Run in Prefix are piped to the Proton tab, comet's to the Game tab.

How: at startup stdout and stderr (fds 1 and 2) are pointed at
logs/terminal.log (opened O_APPEND, so both streams interleave in the order
written). A reader thread follows the file, copies each new chunk to the
real terminal (or wherever NAGO's output went before) and keeps the last
lines for the tab.

A file rather than a pipe on purpose: a child that outlives NAGO keeps
writing to the same place, and a write to a file never fails, where a pipe
with no reader left would kill it with SIGPIPE.

terminal.log is started fresh each run (the previous one is kept as
terminal.prev.log, so a crash's last lines survive) and emptied if it ever
passes _MAX_BYTES. NAGO_NO_CAPTURE=1 turns all of this off."""

import codecs
import collections
import os
import sys
import threading
import time

from PyQt6.QtCore import pyqtSignal, QObject

from .common import NAGO_HOME

LOG_PATH = NAGO_HOME / "logs" / "terminal.log"
_PREV_PATH = NAGO_HOME / "logs" / "terminal.prev.log"
_MAX_BYTES = 20 * 1024 * 1024
_POLL_S = 0.15


class _Bridge(QObject):
    text_ready = pyqtSignal(str)   # new output, from the reader thread


bridge = _Bridge()
lines: "collections.deque[str]" = collections.deque(maxlen=20000)

_lock = threading.Lock()
_state = {"active": False, "term_fd": -1, "read": None, "offset": 0,
          "partial": "", "decoder": None}


def active() -> bool:
    return _state["active"]


def start() -> None:
    """Point fds 1 and 2 at terminal.log and start following it. Call once,
    early in main(), before QApplication exists (Qt's own startup messages
    go to stderr too). Any failure leaves the output as it was."""
    if _state["active"] or os.environ.get("NAGO_NO_CAPTURE", "").strip() in ("1", "true", "yes"):
        return
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists():
            os.replace(LOG_PATH, _PREV_PATH)
        wfd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
        rfh = open(LOG_PATH, "rb")
        term_fd = os.dup(2)            # where output went before (terminal, journal, …)
        os.dup2(wfd, 1)
        os.dup2(wfd, 2)
        os.close(wfd)
    except Exception as e:
        try:
            print(f"[warn] terminal capture off: {e}", file=sys.stderr)
        except Exception:
            pass
        return
    # Python's own streams: line by line, so a print shows up promptly.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    _state.update(active=True, term_fd=term_fd, read=rfh, offset=0, partial="",
                  decoder=codecs.getincrementaldecoder("utf-8")(errors="replace"))
    threading.Thread(target=_follow, name="nago-terminal", daemon=True).start()


def _follow() -> None:
    while True:
        try:
            pump()
        except Exception:
            pass
        time.sleep(_POLL_S)


def pump() -> None:
    """Pass on whatever was written since the last call. Thread-safe; the
    exit path calls it once more so the last lines reach the terminal."""
    if not _state["active"]:
        return
    with _lock:
        rfh = _state["read"]
        size = os.fstat(rfh.fileno()).st_size
        if size < _state["offset"]:          # emptied (size cap) — start over
            _state["offset"] = 0
        if size == _state["offset"]:
            if size > _MAX_BYTES:
                os.truncate(LOG_PATH, 0)
            return
        rfh.seek(_state["offset"])
        data = rfh.read(size - _state["offset"])
        _state["offset"] += len(data)
        if size > _MAX_BYTES:
            # Writers use O_APPEND, so after this they carry on at the new end.
            os.truncate(LOG_PATH, 0)
            _state["offset"] = 0
        try:
            os.write(_state["term_fd"], data)
        except OSError:
            pass                              # terminal closed: keep collecting
        text = _state["decoder"].decode(data)
        if not text:
            return
        parts = (_state["partial"] + text).split("\n")
        _state["partial"] = parts.pop()
        lines.extend(parts)
    try:
        bridge.text_ready.emit(text)
    except Exception:
        pass


def text() -> str:
    """Everything kept, as the terminal shows it: complete lines end with a
    newline, so live output appended after it starts on a line of its own."""
    with _lock:
        return "".join(f"{ln}\n" for ln in lines) + _state["partial"]


def clear() -> None:
    with _lock:
        lines.clear()
        _state["partial"] = ""
