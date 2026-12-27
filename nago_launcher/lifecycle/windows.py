"""Track the Windows program across Wine launcher handoffs, independently of Popen."""

import os
import signal
import threading
from pathlib import Path

from ..prefix import _norm_prefix_path, mangohud_launchers_in_prefix
from ..prefix_paths import wine_data_root
from ..programs import is_helper, launcher_kind, windows_image
from ..wine_reg import _prefix_service_images, _wine_procs_by_prefix

# Store stubs and the game they hand off to, in the same folder. Spell every
# real name out: GTA V's game is GTA5.exe (Legacy) or GTA5_Enhanced.exe, so
# "drop the Play prefix" looked for a GTAV.exe that doesn't exist.
_STORE_HANDOFFS = {
    "playgtav.exe": ("gta5.exe", "gta5_enhanced.exe"),
    "playrdr2.exe": ("rdr2.exe",),
}


def birth(pid):
    """Linux start ticks survive exec and distinguish a recycled PID."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] not in (b"Z", b"X"):
            return int(fields[19])
    except (OSError, ValueError, IndexError):
        pass
    return None


def snapshot(pfx):
    key = _norm_prefix_path(pfx)
    return key, _wine_procs_by_prefix({key}, strict=True).get(key, [])


def stop_verified(targets, session):
    """Pin each process before verifying its identity. Never sweep a Wine prefix."""
    stopped = 0
    for pid, ticks in targets:
        if ticks is None:
            continue
        try:
            fd = os.pidfd_open(pid)
            try:
                if birth(pid) != ticks:
                    continue
                # A process can exec another program without changing PID.
                # Check the live image and prefix again with the pidfd held.
                root = Path(f"/proc/{pid}")
                env = (root / "environ").read_bytes().split(b"\0")
                path = next((os.fsdecode(v[11:]) for v in env if v.startswith(b"WINEPREFIX=")), "")
                cmd = windows_image((root / "cmdline").read_bytes())
                if (path and _norm_prefix_path(path) == session.prefix
                        and cmd == session.images.get(pid) and (pid, ticks) in session.targets):
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    stopped += 1
            finally:
                os.close(fd)
        except (AttributeError, OSError):
            continue
    return stopped


class WindowsSession:
    """One writer (timeline thread). Qt reads immutable PID snapshots."""

    def __init__(self, game, pfx, before, proc):
        self.prefix = _norm_prefix_path(pfx)
        self.exe = os.path.realpath(game["exe_path"]).lower()
        self.spellings = {self.exe, os.path.normpath(game["exe_path"]).lower()}
        self.base = self.exe.rsplit("/", 1)[-1]
        self.data = wine_data_root(pfx)
        self.before = before
        self.existing = {pid for pid, _ in before}
        self.runner_pid = proc.pid
        self.bootstrap = set()
        self.tool = bool(game.get("is_tool") or launcher_kind(self.exe))
        self.launcher = any(launcher_kind(path) for _, path in before)
        self.targets = ()
        self.excluded = frozenset(self.existing)
        self.started = self.rendered = None
        self.failed = False
        self.forced = False
        self.stop = threading.Event()
        self.images = {}
        self.clients = set()
        self.clients_seen = False
        self.store_installed = False
        self.launcher_folders = set()
        # Playtime: (seconds a game was open, last sample, open at that sample).
        # Replaced whole by the watcher thread, so Qt never reads half an update.
        self._clock = (0.0, 0.0, False)
        self.programs_seen = False
        self.warm = self.warm_in(before)

    def _host_path(self, path):
        path = path.replace("\\", "/").lower()
        if path.startswith("/"):
            return path
        if path[1:3] != ":/":
            return ""
        drive = self.data / "dosdevices" / path[:2]
        if drive.is_symlink():
            root = os.path.realpath(drive)
        elif path[0] == "z":
            root = "/"
        elif path[0] == "c":
            root = str(self.data / "drive_c")
        else:
            return ""
        return os.path.normpath(os.path.join(root.lower(), path[3:]))

    def classify(self, rows):
        """Ignore warm programs. Require path evidence for detached children."""
        exact, related, helpers = set(), set(), set()
        for pid, path in rows:
            if pid in self.existing:
                continue
            if is_helper(path) and not (self.tool and self._host_path(path) in self.spellings):
                helpers.add(pid)
                continue
            host = self._host_path(path)
            if host in self.spellings:
                exact.add(pid)
            elif host and host.endswith(".exe"):
                folder = os.path.dirname(self.exe)
                if folder != "/" and host.startswith(folder + "/"):
                    related.add(pid)
        return exact, related, helpers

    def warm_in(self, rows):
        """A program from before Play (a game, a launcher window) is still up.
        Registered services and store helpers don't count: one left over from
        an earlier run used to switch off leftover-service cleanup for the
        whole session, so the runner never exited after the game quit."""
        if not self.existing:
            return False
        services = _prefix_service_images(self.prefix)
        return any(pid in self.existing and path not in services and not is_helper(path)
                   for pid, path in rows)

    def _game_open(self, rows):
        """Is anything but a store launcher up? Decides playtime only.

        Counts every program not known to belong to a launcher, instead of
        requiring a recognised game: an odd extra program costs a few minutes
        too many, an unrecognised game would lose the whole session."""
        self.launcher_folders.update(
            os.path.dirname(path.replace("\\", "/")) + "/" for _, path in rows if launcher_kind(path))
        services = None
        for pid, path in rows:
            if pid in self.existing:
                continue
            self.programs_seen = True
            if pid in self.bootstrap:
                continue
            if self._host_path(path) in self.spellings:
                return True
            if is_helper(path) or self._launcher_part(path):
                continue
            # A protonfix installing something before the game starts.
            if "/winetricks/" in path.replace("\\", "/"):
                continue
            if services is None:
                services = _prefix_service_images(self.prefix)
            if path not in services:
                return True
        return False

    def _launcher_part(self, path):
        path = path.replace("\\", "/")
        # Ubisoft and GOG install games in "games" inside their own folder.
        return any(path.startswith(folder) and not path.startswith(folder + "games/")
                   for folder in self.launcher_folders)

    def tick(self, now, game_open):
        played, since, was_open = self._clock
        self._clock = (played + max(0.0, now - since) if was_open else played, now, game_open)

    def play_seconds(self, now):
        """Seconds the game was open, without launcher, sign-in and restarts.
        None: nothing to go by (a Utility, or no program was ever visible)."""
        if self.tool or not self.programs_seen:
            return None
        played, since, was_open = self._clock
        # Monitoring that broke can't see the game close. Count on from there.
        return played + max(0.0, now - since) if was_open or self.failed else played

    def observe(self, now, rows, tree, scan, roles=None):
        exact, related, helpers = roles or self.classify(rows)
        self.warm = self.warm_in(rows)
        self.clients = {pid for pid, path in rows if launcher_kind(path)}
        self.launcher |= bool(self.clients)
        self.clients_seen |= bool(self.clients)
        # A bootstrapper can start a differently named game in its install
        # directory. Only accept that child with lineage or graphics evidence.
        # A confirmed child may be reparented when the runner exits.
        retained = related & self.alive()
        candidates = (exact - self.bootstrap) | (related & tree) | retained
        # A detached game with a different name must match an explicit
        # handoff, otherwise a sibling mod manager could become a kill target.
        handoff = _STORE_HANDOFFS.get(self.base) if self.launcher else None
        if handoff:
            folder = self.exe.rsplit("/", 1)[0] + "/"
            expected = {folder + name for name in handoff}
            candidates.update(pid for pid, path in rows
                              if pid in related and self._host_path(path) in expected)
        sample = scan(candidates, self.base.encode()) if candidates and not self.tool else None
        if sample and (sample.launcher or not sample.api):
            sample = None
        active = set(retained)
        for pid, path in rows:
            if pid in related and pid in candidates:
                name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
                if sample and name.encode() == sample.name:
                    active.add(pid)
        # Once the actual renderer takes over, don't let an open bootstrap
        # window extend playtime or become the target of Force Terminate.
        if active and self.base.endswith("launcher.exe"):
            self.bootstrap.update(exact)
            self.launcher = True
        active.update(exact - self.bootstrap)
        if active and self.started is None:
            self.started = now
        if sample and self.rendered is None:
            self.rendered = now
        self.images = {pid: path for pid, path in rows if pid in active}
        self.targets = tuple((pid, birth(pid)) for pid in sorted(active))
        self.excluded = frozenset(self.existing | self.bootstrap | helpers |
                                  {p for p, _ in rows if p not in candidates})
        self.tick(now, self._game_open(rows))
        return sample

    def alive(self):
        return {pid for pid, ticks in self.targets if ticks is not None and birth(pid) == ticks}

    def check_installation(self):
        # Runs in the watcher, outside the UI and launch preparation.
        self.store_installed = bool(mangohud_launchers_in_prefix(self.prefix))

    def awaiting_client(self):
        """A store stub has gone and its client may still be on the way.

        Once a client has come and gone (sign-in cancelled, launcher closed)
        nothing else is coming: leftover services must be ended again or the
        runner never exits and the card is stuck on Running. The monitor gives
        this state a longer grace instead of protecting services forever."""
        return bool((self.launcher or self.store_installed) and not self.tool
                    and self.rendered is None and not self.targets
                    and not (self.clients_seen and not self.clients))

    def protect_services(self):
        # awaiting_client() is deliberately not here: it only lengthens the
        # leftover-service grace (monitor.py), it never blocks it.
        return bool(self.warm or self.failed or self.clients)
