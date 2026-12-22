"""Store launchers (Rockstar, Ubisoft…) that open and close together with NAGO.

A game that finds its launcher already signed in skips most of the wait after
Play. The owner timed this on RDR2, so it replaces the old "never prelaunch"
rule, but only for launcher Utilities with "Open when NAGO starts" on.

These launchers were not opened by hand, so they never hide the window, keep it
in the tray, hold the screen awake or raise the "Still running" question.
They close with NAGO: umu waits for a prefix to go quiet before it starts a
game there, and the next NAGO would not know that this one is in use on purpose.
"""

import os
import signal
import threading
import time
from pathlib import Path

from ..logs import _NAGOLog
from ..prefix import _norm_prefix_path, iter_wine_prefixes, resolve_prefix
from ..processes import _kill_wineserver_for_prefix
from ..programs import launcher_kind
from ..wine_reg import _only_launchers_in, _prefix_busy, _restore_tool_dpi

# How long Play waits for a launcher that is still coming up in its prefix.
_OPENING_MAX_S = 60.0
_CLOSE_WAIT_S = 5.0


def can_open_with_nago(game: dict) -> bool:
    return bool(game.get("is_tool") and game.get("game_type") == "proton"
                and launcher_kind(game.get("exe_path") or ""))


class AutoOpen:
    """Mixin for LaunchController."""

    def open_with_nago(self, games) -> None:
        for game in games:
            if not (game.get("open_with_nago") and can_open_with_nago(game)):
                continue
            gid, name = game["id"], game.get("name") or "Launcher"
            try:
                pfx = resolve_prefix(game, persist=False)
                key = _norm_prefix_path(pfx)
                if self.busy(gid):
                    continue
                if not Path(game["exe_path"]).is_file():
                    _NAGOLog.session(f"[auto-open] {name}: skipped, {game['exe_path']} not found")
                    continue
                shared = any(info["prefix"] == key for info in self._auto_opened.values())
                if not shared and _prefix_busy(pfx):
                    # Left over from a crash, or opened outside NAGO. A second
                    # copy would only wait for the first one to close.
                    _NAGOLog.session(f"[auto-open] {name}: skipped, its prefix is already in use")
                    self.status_warning.emit(
                        f"{name} was already running. Close it and restart NAGO if a game won't start.")
                    continue
                self.launch(game)
                if self.busy(gid):
                    self._auto_opened[gid] = {"name": name, "prefix": key, "game": game,
                                              "at": time.monotonic()}
            except Exception as exc:
                _NAGOLog.session(f"[warn] [auto-open] {name} failed: {exc}")

    def auto_opened_ids(self) -> set:
        return {gid for gid in self._auto_opened if self.busy(gid)}

    def _launcher_opening(self, game: dict):
        """(name, ready) for an auto-opened launcher still coming up in this
        game's prefix, else None. Starting the game right then would run Wine
        in a prefix Proton may still be updating. ready() is called from the
        prep thread: it only reads."""
        if game.get("game_type") not in ("proton", "gog"):
            return None
        for ctl in (self, self.peer):
            for gid, info in (ctl._auto_opened.items() if ctl is not None else ()):
                if gid == game.get("id") or not ctl.busy(gid):
                    continue
                if _norm_prefix_path(resolve_prefix(game, persist=False)) != info["prefix"]:
                    continue

                def ready(ctl=ctl, gid=gid, at=info["at"]):
                    session = ctl._windows.get(gid)
                    return (not ctl.busy(gid) or time.monotonic() - at > _OPENING_MAX_S
                            or (session is not None and (session.started is not None
                                                         or session.failed)))
                if not ready():
                    return info["name"], ready
        return None

    def launchers_to_close(self) -> set:
        """Auto-opened launchers nothing else is using, so quitting can end
        them. One with a game beside it, even a game started from the
        launcher's own window, is left alone and named like any other."""
        autos = self.auto_opened_ids()
        idle = set()
        for gid in autos & set(self._running_games):
            key = self._auto_opened[gid]["prefix"]
            try:
                if any(row.get("id") not in autos for row in self._running_prefix_rows(key, gid)):
                    continue
                if not _only_launchers_in(key):
                    continue
            except Exception as exc:
                _NAGOLog.session(f"[warn] [auto-open] could not check launcher {gid}: {exc}")
                continue
            idle.add(gid)
        return idle

    def close_launchers(self, gids) -> list:
        """End these launchers. Returns the threads, which quitting waits for."""
        threads = []
        for gid in gids:
            info = self._auto_opened.pop(gid, None)
            entry = self._running_games.get(gid)
            if info is None or entry is None:
                continue
            thread = threading.Thread(target=_close, daemon=True, name=f"nago-close-launcher-{gid}",
                                      args=(info, entry[0], self._tool_dpi_restore.pop(gid, None)))
            thread.start()
            threads.append(thread)
        return threads


def _close(info: dict, proc, dpi) -> None:
    key = info["prefix"]
    # What `wineserver -k` sends: Wine ends its programs and saves the
    # registry. Sent directly because the host may have no matching wineserver.
    for folder, prefix in iter_wine_prefixes(skip_pid=str(os.getpid())):
        try:
            if prefix == key and (folder / "comm").read_text().strip().startswith("wineserver"):
                os.kill(int(folder.name), signal.SIGINT)
        except (OSError, ValueError):
            pass
    deadline = time.monotonic() + _CLOSE_WAIT_S
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is None:
        try:
            literal = str(resolve_prefix(info["game"], persist=False))
        except Exception:
            literal = key
        _kill_wineserver_for_prefix(literal)
    if dpi:
        _restore_tool_dpi(*dpi)
    _NAGOLog.session(f"[auto-open] {info['name']} closed with NAGO")
