"""What NAGO itself prints to a terminal, also shown in the logs drawer's
Terminal tab.

Only NAGO's own output: everything written through Python's sys.stdout and
sys.stderr (prints, warnings, uncaught errors and tracebacks from any
thread, the [warn] lines the session log echoes) and Qt's messages about
NAGO's windows. Programs NAGO starts (Wine, umu, tools) and system
libraries (graphics drivers, …) write to the terminal directly, as before,
and stay out of the tab: those have their own tabs or aren't NAGO's.

How: sys.stdout and sys.stderr are wrapped so each write still goes to the
terminal exactly as before and is also kept for the tab (and appended to
logs/terminal.log; the previous run's is kept as terminal.prev.log). Qt's
messages are routed into sys.stderr, which is where Qt prints them anyway.
NAGO_NO_CAPTURE=1 turns all of this off."""

import collections
import os
import sys
import threading

from PyQt6.QtCore import pyqtSignal, QObject, QtMsgType, qInstallMessageHandler

from .common import NAGO_HOME

LOG_PATH = NAGO_HOME / "logs" / "terminal.log"
_PREV_PATH = NAGO_HOME / "logs" / "terminal.prev.log"
_MAX_BYTES = 20 * 1024 * 1024


class _Bridge(QObject):
    text_ready = pyqtSignal(str)   # new output; may be emitted from any thread


bridge = _Bridge()
lines: "collections.deque[str]" = collections.deque(maxlen=20000)

_lock = threading.RLock()
_busy = threading.local()          # re-entry guard (a write that triggers a write)
_state = {"active": False, "partial": "", "file": None}


def active() -> bool:
    return _state["active"]


class _Tee:
    """Stands in for sys.stdout / sys.stderr: writes go to the original
    stream unchanged, then into the tab. Everything else (fileno, isatty,
    encoding, …) is the original's, so code that needs the real stream
    still gets it."""

    def __init__(self, orig):
        self._orig = orig

    def write(self, s):
        n = len(s)
        if self._orig is not None:
            try:
                n = self._orig.write(s)
            except Exception:
                pass
        if s:
            _record(s)
        return n

    def writelines(self, seq):
        for s in seq:
            self.write(s)

    def flush(self):
        if self._orig is not None:
            try:
                self._orig.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._orig, name)


def _record(s: str) -> None:
    if getattr(_busy, "on", False):
        return
    _busy.on = True
    try:
        with _lock:
            parts = (_state["partial"] + s).split("\n")
            _state["partial"] = parts.pop()
            lines.extend(parts)
            f = _state["file"]
            if f is not None:
                try:
                    f.write(s)
                    if f.tell() > _MAX_BYTES:
                        f.seek(0)
                        f.truncate()
                except Exception:
                    pass
        try:
            bridge.text_ready.emit(s)
        except Exception:
            pass
    finally:
        _busy.on = False


_QT_LEVEL = {QtMsgType.QtDebugMsg: "debug", QtMsgType.QtInfoMsg: "info",
             QtMsgType.QtWarningMsg: "warning", QtMsgType.QtCriticalMsg: "critical",
             QtMsgType.QtFatalMsg: "fatal"}


def _qt_message(mode, context, message) -> None:
    """Qt's own messages, printed where Qt prints them (stderr), now through
    the tee. Category prefix as Qt shows it (e.g. 'qt.qpa.wayland: …')."""
    cat = getattr(context, "category", None) or ""
    prefix = f"{cat}: " if cat and cat != "default" else ""
    level = _QT_LEVEL.get(mode, "")
    tag = f"[Qt {level}] " if level in ("critical", "fatal") else ""
    try:
        sys.stderr.write(f"{tag}{prefix}{message}\n")
    except Exception:
        pass


def start() -> None:
    """Wrap sys.stdout/sys.stderr and route Qt's messages. Call once, early
    in main(), before QApplication exists. Any failure leaves output as it
    was."""
    if _state["active"] or os.environ.get("NAGO_NO_CAPTURE", "").strip().lower() in (
            "1", "true", "yes", "on"):
        return
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists():
            os.replace(LOG_PATH, _PREV_PATH)
        _state["file"] = open(LOG_PATH, "w", encoding="utf-8", errors="replace",
                              buffering=1)
    except Exception:
        _state["file"] = None           # the tab still works without the file
    sys.stdout = _Tee(sys.stdout)
    sys.stderr = _Tee(sys.stderr)
    qInstallMessageHandler(_qt_message)
    _state["active"] = True


def pump() -> None:
    """Flush before exit (os._exit skips Python's own flush)."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:
            pass
    f = _state["file"]
    if f is not None:
        try:
            f.flush()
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
