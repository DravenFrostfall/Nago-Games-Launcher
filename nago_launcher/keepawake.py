"""Keeping the screen awake while a controller is in use (gamepad activity + idle inhibitor)."""

import fcntl
import os
import select
import struct
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer

from .config import get_setting
from .common import APP_NAME
from .logs import _NAGOLog
from .prefix import parse_env_lines


# ── Controller keep-awake ───────────────────────────────────────────────────
# Desktops count keyboard and mouse as activity, not game controllers, and
# Wine/Proton games launched outside Steam don't ask the desktop to stay
# awake. So a controller-only session dimmed after the idle timeout. While a
# game runs, NAGO watches gamepad input itself and holds the desktop's
# standard "don't go idle" request only while a controller has been used
# within the idle window. Walk away and it lets go, so normal dimming (and
# OLED burn-in protection) still works.
# Overrides, read from the entry's env vars, then the global env
# vars, then NAGO's own environment:
#   NAGO_CONTROLLER_KEEPAWAKE=0   off
#   NAGO_CONTROLLER_IDLE_MIN=<n>  idle window in minutes (default 5)
_KEEPAWAKE_DEFAULT_MIN = 5
_EV_KEY, _EV_ABS = 0x01, 0x03
_INPUT_EVENT = struct.Struct("llHHi")   # struct input_event (64-bit)
_STICK_AXES = (0x00, 0x01, 0x03, 0x04)            # ABS_X/Y, ABS_RX/RY
_TRIGGER_AXES = (0x02, 0x05, 0x09, 0x0a)          # ABS_Z/RZ, ABS_GAS/BRAKE
_HAT_AXES = tuple(range(0x10, 0x18))              # ABS_HAT0X .. HAT3Y
_AXIS_THRESHOLD = 0.30   # fraction of travel that counts as real use (drift-proof)


def _sysfs_bitmap(path: Path) -> int:
    """Parse a /sys input capability bitmap (hex words, most significant
    first, one per C long) into an int. 0 on any problem."""
    try:
        words = path.read_text().split()
    except Exception:
        return 0
    bits_per_word = struct.calcsize("l") * 8
    val = 0
    for w in words:
        try:
            val = (val << bits_per_word) | int(w, 16)
        except ValueError:
            return 0
    return val


def _find_gamepads() -> list:
    """/dev/input/eventN paths of game controllers: devices with joystick or
    gamepad buttons (BTN_JOYSTICK..BTN_THUMBR, 0x120-0x13f). Keyboards and
    mice never have those. Motion-sensor nodes (a DualSense's gyro, which
    reports constantly) are skipped via INPUT_PROP_ACCELEROMETER."""
    out = []
    try:
        nodes = sorted(Path("/sys/class/input").glob("event*"))
    except Exception:
        return out
    pad_mask = ((1 << 0x20) - 1) << 0x120
    for node in nodes:
        dev = node / "device"
        if _sysfs_bitmap(dev / "properties") & (1 << 0x06):
            continue
        if _sysfs_bitmap(dev / "capabilities" / "key") & pad_mask:
            out.append(f"/dev/input/{node.name}")
    return out


class _GamepadActivity(threading.Thread):
    """Background reader: records the last time any controller was really
    used — a button press, a stick pushed past _AXIS_THRESHOLD of its travel,
    a trigger pulled past it, or the d-pad. Small stick drift never counts.
    Rescans every few seconds so controllers plugged in mid-game are picked
    up. Blocks in select(), so it costs nothing while you're not playing."""

    def __init__(self):
        super().__init__(name="nago-gamepad-activity", daemon=True)
        self.stop_evt = threading.Event()
        self.last_activity = 0.0
        self.found = 0        # controllers present at the last scan
        self.readable = 0     # of those, how many NAGO may read
        self.scanned = False  # True once the first scan has run
        self._fds: dict = {}  # path -> (fd, {axis: (min, max)})

    def _absinfo(self, fd: int, code: int):
        try:
            req = (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + code)
            _v, lo, hi, *_ = struct.unpack("6i", fcntl.ioctl(fd, req, bytes(24)))
            return (lo, hi) if hi > lo else None
        except Exception:
            return None

    def _rescan(self):
        paths = _find_gamepads()
        for p in list(self._fds):
            if p not in paths:
                try:
                    os.close(self._fds.pop(p)[0])
                except Exception:
                    pass
        for p in paths:
            if p in self._fds:
                continue
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            axes = {}
            for code in _STICK_AXES + _TRIGGER_AXES:
                info = self._absinfo(fd, code)
                if info:
                    axes[code] = info
            self._fds[p] = (fd, axes)
        self.found, self.readable = len(paths), len(self._fds)
        self.scanned = True

    def _is_use(self, axes: dict, etype: int, code: int, value: int) -> bool:
        if etype == _EV_KEY:
            return value == 1 and code >= 0x100
        if etype != _EV_ABS:
            return False
        if code in _HAT_AXES:
            return value != 0
        rng = axes.get(code)
        if not rng:
            return False
        lo, hi = rng
        if code in _STICK_AXES:
            half = (hi - lo) / 2
            return abs(value - (lo + half)) > _AXIS_THRESHOLD * half
        return (value - lo) > _AXIS_THRESHOLD * (hi - lo)

    def run(self):
        size = _INPUT_EVENT.size
        next_scan = 0.0
        while not self.stop_evt.is_set():
            now = time.monotonic()
            # Hotplug check every 15 s (a controller plugged in mid-game is
            # picked up well within the idle window, minutes long); the
            # select wakes on input, otherwise every 5 s to see stop_evt.
            if now >= next_scan:
                self._rescan()
                next_scan = now + 15.0
            fds = {v[0]: v[1] for v in self._fds.values()}
            if not fds:
                self.stop_evt.wait(max(0.5, next_scan - time.monotonic()))
                continue
            try:
                ready, _, _ = select.select(list(fds), [], [], 5.0)
            except (OSError, ValueError):
                next_scan = 0.0
                continue
            for fd in ready:
                try:
                    data = os.read(fd, size * 64)
                except BlockingIOError:
                    continue
                except OSError:          # unplugged
                    next_scan = 0.0
                    continue
                axes = fds[fd]
                for off in range(0, len(data) - size + 1, size):
                    _s, _u, etype, code, value = _INPUT_EVENT.unpack_from(data, off)
                    if self._is_use(axes, etype, code, value):
                        self.last_activity = time.monotonic()
                        break
        for fd, _a in self._fds.values():
            try:
                os.close(fd)
            except Exception:
                pass
        self._fds.clear()


def _qmeta_uint() -> int:
    """QMetaType id for uint32 — D-Bus 'u' arguments must be typed explicitly."""
    from PyQt6.QtCore import QMetaType
    return QMetaType.Type.UInt.value


class _IdleInhibitor:
    """Holds / releases the desktop's 'don't go idle' request over D-Bus.
    xdg-desktop-portal Inhibit (idle flag) first — every desktop with portals
    honours it — then org.freedesktop.ScreenSaver as a fallback. Both are
    tied to NAGO's D-Bus connection, so a crash releases them on its own."""

    def __init__(self):
        self._portal_handle = ""
        self._ss_cookie = None
        try:
            from PyQt6.QtDBus import QDBusConnection
            self._bus = QDBusConnection.sessionBus()
            if not self._bus.isConnected():
                self._bus = None
        except Exception:
            self._bus = None

    @property
    def held(self) -> bool:
        return bool(self._portal_handle) or self._ss_cookie is not None

    def _call(self, service, path, iface, method, args):
        from PyQt6.QtDBus import QDBusMessage
        msg = QDBusMessage.createMethodCall(service, path, iface, method)
        msg.setArguments(args)
        reply = self._bus.call(msg, timeout=2000)
        if reply.type() != QDBusMessage.MessageType.ReplyMessage:
            raise RuntimeError(reply.errorName() or "no reply")
        return reply.arguments()

    def hold(self, reason: str) -> str:
        """Returns which mechanism took ('portal' / 'screensaver') or ''."""
        if self.held or self._bus is None:
            return "portal" if self._portal_handle else ("screensaver" if self.held else "")
        from PyQt6.QtDBus import QDBusArgument
        try:
            res = self._call("org.freedesktop.portal.Desktop",
                             "/org/freedesktop/portal/desktop",
                             "org.freedesktop.portal.Inhibit", "Inhibit",
                             ["", QDBusArgument(8, _qmeta_uint()),
                              {"reason": reason}])
            handle = res[0].path() if res and hasattr(res[0], "path") else str(res[0] if res else "")
            if handle:
                self._portal_handle = handle
                return "portal"
        except Exception:
            pass
        try:
            res = self._call("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                             "org.freedesktop.ScreenSaver", "Inhibit", [APP_NAME, reason])
            if res:
                self._ss_cookie = int(res[0])
                return "screensaver"
        except Exception:
            pass
        return ""

    def release(self) -> None:
        if self._bus is None:
            return
        from PyQt6.QtDBus import QDBusArgument
        if self._portal_handle:
            try:
                self._call("org.freedesktop.portal.Desktop", self._portal_handle,
                           "org.freedesktop.portal.Request", "Close", [])
            except Exception:
                pass
            self._portal_handle = ""
        if self._ss_cookie is not None:
            try:
                self._call("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                           "org.freedesktop.ScreenSaver", "UnInhibit",
                           [QDBusArgument(self._ss_cookie, _qmeta_uint())])
            except Exception:
                pass
            self._ss_cookie = None


class _ControllerKeepAwake(QObject):
    """Every 5s while any game runs (and hasn't opted out): keep the desktop
    awake for as long as a controller was used within the idle window. The
    timer runs only while a game does — wake() at launch, and it stops itself
    on the first tick with nothing running.
    running_games: callable → list of game dicts currently running.
    get_config: callable → the current NAGO config (for global env vars).

    If controllers are present but none can be read (no permission on the
    device), it falls back to holding the request for the whole session and
    logs that once — a dim mid-game is worse than no dim while paused."""

    def __init__(self, running_games, get_config, parent=None):
        super().__init__(parent)
        self._running = running_games
        self._cfg = get_config
        self._reader = None
        self._inhibit = _IdleInhibitor()
        self._fallback_logged = False
        self._retry_at = 0.0
        self._last_status = None   # (found, readable) last written to the log
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._tick)

    def wake(self):
        """A game was just launched: start ticking (no-op if already)."""
        if not self._timer.isActive():
            self._timer.start()

    def _setting(self, game: dict, key: str) -> str:
        from .library_page import LibraryPage  # late import: library_page imports this module
        per_game = LibraryPage._parse_env_vars(game.get("env_vars") or "")
        if key in per_game:
            return str(per_game[key]).strip()
        glob = parse_env_lines(get_setting("global_env", self._cfg() or {}))
        if key in glob:
            return str(glob[key]).strip()
        return os.environ.get(key, "").strip()

    def _stop_reader(self):
        if self._reader is not None:
            self._reader.stop_evt.set()
            self._reader = None

    def _tick(self):
        try:
            games = [g for g in (self._running() or [])
                     if self._setting(g, "NAGO_CONTROLLER_KEEPAWAKE").lower()
                     not in ("0", "false", "no", "off")]
        except Exception as e:
            _NAGOLog.session(f"[warn] keep-awake: {e}")
            games = []
        if not games:
            self._stop_reader()
            if self._inhibit.held:
                self._inhibit.release()
                _NAGOLog.session("[keep-awake] released — no game running")
            self._fallback_logged = False
            self._last_status = None
            # Nothing running (or every running game opted out): park until
            # the next launch wakes it.
            try:
                if not (self._running() or []):
                    self._timer.stop()
            except Exception:
                self._timer.stop()
            return
        if self._reader is None:
            self._reader = _GamepadActivity()
            self._reader.start()
        # Longest window any running game asks for; default when none sets it.
        _vals = []
        for g in games:
            try:
                _v = float(self._setting(g, "NAGO_CONTROLLER_IDLE_MIN"))
                if _v > 0:
                    _vals.append(_v)
            except ValueError:
                pass
        idle_min = max(_vals) if _vals else _KEEPAWAKE_DEFAULT_MIN
        r = self._reader
        # One line per change in what NAGO can see, so the Session log always
        # says whether the controller was found — without it, "no keep-awake
        # lines" couldn't tell 'controller unused' from 'controller not seen'.
        if r.scanned and (r.found, r.readable) != self._last_status:
            self._last_status = (r.found, r.readable)
            if r.found == 0:
                _NAGOLog.session("[keep-awake] game running — no controller connected")
            else:
                _NAGOLog.session(f"[keep-awake] game running — {r.found} controller(s) "
                                 f"found, {r.readable} readable; idle window "
                                 f"{idle_min:g} min")
        fallback = r.found > 0 and r.readable == 0
        if fallback and not self._fallback_logged:
            _NAGOLog.session("[keep-awake] controller found but not readable (device "
                             "permissions) — keeping the screen awake for the whole game")
            self._fallback_logged = True
        want = fallback or (time.monotonic() - r.last_activity) < idle_min * 60
        if want and not self._inhibit.held and time.monotonic() >= self._retry_at:
            how = self._inhibit.hold("Playing with a game controller")
            if how:
                _NAGOLog.session(f"[keep-awake] holding screen awake ({how}) — "
                                 + ("for the whole game (controller not readable)"
                                    if fallback else "controller in use"))
            else:
                # Don't hammer D-Bus from the UI thread every tick.
                self._retry_at = time.monotonic() + 60
                _NAGOLog.session("[warn] keep-awake: desktop refused the idle "
                                 "inhibit (no portal or ScreenSaver service) — "
                                 "retrying in 60s")
        elif not want and self._inhibit.held:
            self._inhibit.release()
            _NAGOLog.session(f"[keep-awake] released — controller idle "
                             f"{idle_min:g} min")
