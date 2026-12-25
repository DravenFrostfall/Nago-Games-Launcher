"""Startup: single-instance lock, main() and the Qt application run loop."""

import os
import signal
import socket
import struct
import sys
import time

from PyQt6.QtCore import pyqtSignal, QObject, QTimer
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from .config import load_config, set_aside_damaged
from .common import APP_NAME, NAGO_HOME, VERSION
from .logs import _NAGOLog
from .gog import sweep_orphan_comets
from .assets import LOGO_PATH
from .theme import _apply_palette, _apply_stylesheet
from .icons import _load_inter_font, _load_phosphor_font
from .widgets_base import NAGOStyle
from .tooltips import NAGOToolTipFilter
from .menus import NAGOEditMenuFilter
from .prefix import _since_launch_ms
from .display import invalidate_display_probe
from .main_window import MainWindow
from . import terminal_capture


# Quit-path refcount pin: _run_app() parks (app, win) here so QApplication is
# never deallocated (SIP 13.11 + Py3.14 SEGVs during that dealloc). See the
# comment at the tail of _run_app(). Never assign None to this.
_PINNED_QT_ROOTS = None


# ── Entry point ────────────────────────────────────────────────────────────────
# ── Single-instance lock ──────────────────────────────────────────────────────
# A Linux abstract-namespace Unix socket, one name per user:
# "\0nago-launcher-<uid>". Abstract names have no file behind them, so:
#  • bind() IS the lock, and it's atomic — two NAGOs started at the same
#    moment can't both win (the old connect → unlink → bind on a file in /tmp
#    could: both saw no listener, the second unlinked the first's socket);
#  • the kernel drops the name the instant the process dies, crash included
#    — no stale socket to detect and clean up;
#  • nothing in /tmp shared between users, no path to derive.
# Second instance: bind fails with EADDRINUSE → connect, send "raise", exit.
# The first instance listens through a QSocketNotifier on the GUI event loop
# — no thread parked in accept() for the app's lifetime. Connections from
# another user (abstract names have no file permissions) are ignored via
# SO_PEERCRED. Abstract names are per network namespace, which a desktop
# session shares.
_INSTANCE_NAME = f"\0nago-launcher-{os.getuid()}"


class _RaiseSignalEmitter(QObject):
    """Owns the listening socket; emits raise_window when a second instance
    asks. listen() needs the QApplication, so _run_app calls it."""
    raise_window = pyqtSignal()

    def __init__(self, srv: socket.socket):
        super().__init__()
        self._srv = srv
        self._notifier = None

    def listen(self) -> None:
        from PyQt6.QtCore import QSocketNotifier
        self._srv.setblocking(False)
        self._notifier = QSocketNotifier(self._srv.fileno(),
                                         QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._on_ready)

    def _on_ready(self, *_a) -> None:
        while True:
            try:
                conn, _ = self._srv.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            with conn:
                try:
                    cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                           struct.calcsize("3i"))
                    if struct.unpack("3i", cred)[1] != os.getuid():
                        continue
                    conn.settimeout(0.5)
                    if conn.recv(16).strip() == b"raise":
                        self.raise_window.emit()
                except OSError:
                    pass


def _acquire_instance_lock() -> socket.socket:
    """Try to become the first instance; return the bound, listening socket.
    Exits the process (sys.exit) if another instance is already running —
    after asking it to raise its window."""
    for _attempt in range(3):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(_INSTANCE_NAME)
            srv.listen(4)
            return srv
        except OSError:
            srv.close()
        # Name taken — another NAGO is running. Ask it to come forward.
        try:
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.settimeout(0.5)
            c.connect(_INSTANCE_NAME)
            c.sendall(b"raise")
            c.close()
            sys.exit(0)  # second instance — exit silently
        except OSError:
            # It was exiting between our bind and connect; try to take over.
            time.sleep(0.1)
    # Couldn't settle it (should not happen): run without the guard rather
    # than refuse to start.
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def main():
    # Single-instance check — exits here if another instance is running
    _srv = _acquire_instance_lock()
    # From here everything NAGO (and what it starts) prints also goes to the
    # logs drawer's Terminal tab (after the lock, so a second instance's
    # message stays plain).
    terminal_capture.start()

    # Force Fusion style BEFORE QApplication so file dialogs inherit dark palette
    os.environ.setdefault("QT_QPA_PLATFORMTHEME", "")
    # NAGOStyle (installed in _run_app) wraps Fusion — no need to pre-set it here.

    # _safe_excepthook is already installed at module level above.

    # Top-level guard: if anything raises before or after app.exec(), we catch it
    # here so the exception is never alive during interpreter shutdown.  Python 3.14
    # changed how it cleans up exception state on exit; a live traceback that holds
    # a reference to a QApplication or QWidget (via local variables in stack frames)
    # causes SIP to try to access an already-destroyed C++ object → SIGSEGV.
    # NOTE: BaseException (not Exception) so SystemExit / KeyboardInterrupt are
    # also caught and don't escape to Python's internal _PyErr_PrintEx path.
    _emitter = _RaiseSignalEmitter(_srv)
    _exit_code = 0
    try:
        _exit_code = _run_app(_emitter)
    except BaseException as _exc:  # noqa: BLE001
        import traceback as _tb
        _tb.print_exc()
        _exit_code = 1
        if isinstance(_exc, Exception) and not _window_opened:
            _report_failed_start(_exc)
    finally:
        # Scrub all exception/traceback state from the interpreter before shutdown.
        # Qt is intentionally never torn down (see _run_app tail); we os._exit()
        # below, so this scrub is belt-and-suspenders — it only matters if an
        # exception path somehow reaches interpreter shutdown instead.
        for _attr in ("last_exc", "last_traceback", "last_value", "last_type"):
            try:
                setattr(sys, _attr, None)
            except AttributeError:
                pass
        sys.excepthook = sys.__excepthook__

    # os._exit() bypasses Python's GC and interpreter shutdown entirely. Qt is
    # deliberately NEVER torn down (_run_app() returns with win/app still
    # alive) — see the comment there: `del app` triggers SIP's crash-prone
    # wrapper-registry walk on Py3.14 + SIP 13.11. The OS reclaims everything
    # when the process exits.
    try:
        _srv.close()
    except Exception:
        pass
    # os._exit skips Python's flush: pass the last lines on to the terminal.
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        terminal_capture.pump()
    except Exception:
        pass
    os._exit(_exit_code)


# Set once the main window is up. An error before that would otherwise just
# leave the desktop icon doing nothing.
_window_opened = False


def _report_failed_start(exc: Exception) -> None:
    """Say why NAGO didn't open. Must not depend on anything that failed."""
    recovery = NAGO_HOME / "recovery"
    text = f"{type(exc).__name__}: {exc}"
    if recovery.is_dir():
        text += f"\n\nIf your library is damaged, earlier copies of it are in:\n{recovery}"
    try:
        from .widgets_base import NAGOMessageBox
        NAGOMessageBox.critical(None, "NAGO couldn't start", text)
    except Exception:
        try:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.critical(None, "NAGO couldn't start", text)
        except Exception as err:
            print(f"Could not show the startup error: {err}", file=sys.stderr)


def _quit_on_signals(win: MainWindow) -> tuple:
    """Logging out, shutting down and Ctrl+C in a terminal end programs with a
    signal. Quit properly on it, so playtime and the window are saved.

    Python runs its signal handlers between lines of Python, and an idle Qt
    loop runs none. So the signal also lands in a socket that Qt watches."""
    from PyQt6.QtCore import QSocketNotifier
    inbox, outbox = socket.socketpair()
    for end in (inbox, outbox):
        end.setblocking(False)
    signal.set_wakeup_fd(outbox.fileno(), warn_on_full_buffer=False)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:      # nohup: stay running
            signal.signal(sig, lambda *_: None)
    notifier = QSocketNotifier(inbox.fileno(), QSocketNotifier.Type.Read, win)

    def arrived(*_):
        try:
            # Other signals are written here too; only these mean quit.
            asked = set(inbox.recv(64)) & {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
        except OSError:
            return
        if asked:
            win.quit_from_signal()
    notifier.activated.connect(arrived)
    return inbox, outbox, notifier


def _run_app(_emitter: "_RaiseSignalEmitter") -> int:
    global _window_opened
    _m0 = _since_launch_ms()           # Python start-up + imports + module code
    _t0 = time.perf_counter()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(VERSION)
    # Tell KDE/GNOME the desktop file name so startup-notification is dismissed
    # as soon as the window appears, stopping the bouncing cursor immediately.
    app.setDesktopFileName("nago-launcher")
    # App-wide icon (used by file dialogs, message boxes, splash, etc.)
    if LOGO_PATH.exists():
        app.setWindowIcon(QIcon(str(LOGO_PATH)))

    # Load the Phosphor icon font before any widgets are built
    _load_phosphor_font()

    # Drop the cached display-tool output whenever the screen layout changes,
    # so a monitor being plugged in, unplugged, or re-moded is picked up
    # immediately rather than waiting out _DISPLAY_PROBE_TTL. Qt's own screen
    # signals are used rather than a KDE/GNOME-specific watcher, so this stays
    # DE-agnostic. Per-screen signals are re-bound on screenAdded so new
    # monitors are covered too.
    def _wire_screen_invalidation(screen):
        try:
            screen.geometryChanged.connect(lambda *_: invalidate_display_probe())
            screen.refreshRateChanged.connect(lambda *_: invalidate_display_probe())
            screen.physicalDotsPerInchChanged.connect(lambda *_: invalidate_display_probe())
        except Exception:
            pass

    try:
        for _scr in app.screens():
            _wire_screen_invalidation(_scr)
        app.screenAdded.connect(lambda s: (invalidate_display_probe(),
                                           _wire_screen_invalidation(s)))
        app.screenRemoved.connect(lambda *_: invalidate_display_probe())
        app.primaryScreenChanged.connect(lambda *_: invalidate_display_probe())
    except Exception as e:
        _NAGOLog.session(f"[warn] display probe invalidation not wired: {e}")

    # Bundled Inter UI font — loaded before any widgets so QSS and the app
    # default font resolve to it from the first paint.
    _load_inter_font()

    # Apply palette (dark or light) based on saved theme preference.
    # _apply_stylesheet (called below) also calls _apply_palette, but doing it
    # here first ensures file dialogs and message boxes that Qt creates before
    # MainWindow inherit the correct palette from the start.
    damaged = set_aside_damaged()
    profile = load_config()
    _apply_palette(app, profile)

    # Install NAGO's custom style proxy — draws checkboxes using Phosphor icons.
    app.setStyle(NAGOStyle("Fusion"))

    # Custom rounded tooltips — replaces native QToolTip app-wide.
    # Parented to app (QObject) so it stays alive for the app's lifetime.
    _tooltip_filter = NAGOToolTipFilter(app)
    app.installEventFilter(_tooltip_filter)

    # NAGO-styled right-click menu for every text input — replaces Qt's
    # createStandardContextMenu(), which is the one menu in the app that never
    # went through _menu_stylesheet/_make_menu_row. Parented to app so it
    # outlives every widget it serves.
    _edit_menu_filter = NAGOEditMenuFilter(app)
    app.installEventFilter(_edit_menu_filter)

    # Load and apply stylesheet with accent color from config.
    _apply_stylesheet(app, profile)

    # Clear comet instances orphaned by a previous hard crash — a crash skips
    # closeEvent, so yesterday's comet would still hold port 9977 and get
    # silently reused with an hours-stale access token. Path-scoped to
    # COMET_BIN, so Heroic's or a hand-run comet is never touched.
    # NOTE: with two NAGO instances, the second would sweep the first's comet.
    try:
        sweep_orphan_comets()
    except Exception:
        pass

    _t1 = time.perf_counter()
    win = MainWindow()
    _t2 = time.perf_counter()
    _emitter.raise_window.connect(win._raise_window)
    _emitter.listen()
    win.show()
    _window_opened = True
    win._quit_signals = _quit_on_signals(win)      # kept as long as the window
    if damaged:
        QTimer.singleShot(300, lambda: win.report_damaged_settings(damaged))
    QTimer.singleShot(400, win.offer_interrupted_restores)
    # One line in the session log per start, written at first frame:
    # "[startup] window on screen 412 ms after launch (python+code 180 ·
    # Qt+theme 30 · window 150 · show 12)". Tells which stage is slow on the
    # actual machine instead of guessing.
    win._startup_marks = (f"python+code {_m0} · Qt+theme {int((_t1 - _t0) * 1000)} · "
                          f"window {int((_t2 - _t1) * 1000)} · "
                          f"show {int((time.perf_counter() - _t2) * 1000)} ms")

    # Keyboard shortcuts
    from PyQt6.QtGui import QShortcut, QKeySequence
    QShortcut(QKeySequence("Ctrl+N"), win, activated=win._add_game)
    QShortcut(QKeySequence("Ctrl+,"), win, activated=lambda: win._show_settings())
    QShortcut(QKeySequence("Ctrl+L"), win,
              activated=lambda: win._set_logs_open(not win._logs_drawer.isVisible()))
    QShortcut(QKeySequence("Ctrl+F"), win, activated=lambda: win.search_box.setFocus())
    QShortcut(QKeySequence("Escape"), win,
              activated=lambda: (win.search_box.clear(), win.search_box.clearFocus()))

    exit_code = app.exec()
    try:
        win.finish_comets()
    except Exception as e:
        print(f"[comet] cleanup on quit failed: {e}", file=sys.stderr)

    # Keep both wrappers alive until main calls os._exit(). Returning with
    # only local references would release QApplication as the frame unwinds.
    # Python 3.14 with SIP 13.11 walks every wrapper at this point, and one
    # stale wrapper can segfault in cleanup_qobject. _NAGOThread workers have
    # already stopped. Recheck teardown on Fedora with SIP 13.12 or newer.
    global _PINNED_QT_ROOTS
    _PINNED_QT_ROOTS = (app, win)

    return exit_code
