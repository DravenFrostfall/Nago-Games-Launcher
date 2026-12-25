"""Turning Bluetooth game controllers off once you're done playing."""

from pathlib import Path
import re
import threading

from .keepawake import _find_gamepads
from .logs import _NAGOLog

_BLUEZ = "org.bluez"


def _call(path, iface, method, *args):
    """One question to BlueZ, the system's Bluetooth service."""
    from PyQt6.QtDBus import QDBusConnection, QDBusMessage
    msg = QDBusMessage.createMethodCall(_BLUEZ, path, iface, method)
    msg.setArguments(list(args))
    msg.setAutoStartService(False)
    reply = QDBusConnection.systemBus().call(msg, timeout=5000)
    if reply.type() != QDBusMessage.MessageType.ReplyMessage:
        raise OSError(reply.errorMessage() or reply.errorName() or "no reply")
    return (reply.arguments() or [None])[0]


def _children(path) -> list:
    # GetManagedObjects lists it all at once, but PyQt can't read its reply.
    return re.findall(r'<node name="([^"/]+)"', _call(
        path, "org.freedesktop.DBus.Introspectable", "Introspect") or "")


def _gamepad_addresses() -> set:
    """Bluetooth addresses of the inputs the kernel lists as gamepads."""
    found = set()
    for node in _find_gamepads():
        try:
            found.add(Path(f"/sys/class/input/{Path(node).name}/device/uniq").read_text().strip().upper())
        except OSError:
            pass
    return found - {""}


def _is_controller(device: dict, gamepads: set) -> bool:
    """Never a headset, keyboard or mouse: those say so in their Icon. One
    without any has to be a gamepad to the kernel."""
    icon = device.get("Icon") or ""
    return icon == "input-gaming" or (not icon and str(device.get("Address")).upper() in gamepads)


def turn_off() -> list:
    """Disconnect connected Bluetooth controllers, which switches them off.
    Bluetooth and every other device stay on. Returns the names. Blocking."""
    done, gamepads = [], None
    for adapter in _children("/org/bluez"):
        for name in _children(f"/org/bluez/{adapter}"):
            if not name.startswith("dev_"):
                continue
            path = f"/org/bluez/{adapter}/{name}"
            try:
                device = _call(path, "org.freedesktop.DBus.Properties", "GetAll", "org.bluez.Device1")
                if not device.get("Connected"):
                    continue
                if gamepads is None:
                    gamepads = _gamepad_addresses()
                if _is_controller(device, gamepads):
                    _call(path, "org.bluez.Device1", "Disconnect")
                    done.append(device.get("Alias") or device.get("Address") or name)
            except OSError as exc:
                _NAGOLog.session(f"[controllers] {name}: {exc}")
    return done


def turn_off_in_background() -> None:
    def run():
        try:
            names = turn_off()
        except Exception as exc:        # no Bluetooth, or its service isn't running
            _NAGOLog.session(f"[controllers] Bluetooth not available: {exc}")
            return
        _NAGOLog.session("[controllers] turned off " + ", ".join(names) if names
                         else "[controllers] no Bluetooth controller connected")
    threading.Thread(target=run, name="nago-controllers-off", daemon=True).start()
