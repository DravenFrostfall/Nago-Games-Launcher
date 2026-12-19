"""Track the Windows program across Wine launcher handoffs, independently of Popen."""

import os
import signal
import threading
from pathlib import Path

from ..prefix import _norm_prefix_path, mangohud_launchers_in_prefix
from ..prefix_paths import wine_data_root
from ..programs import is_helper, launcher_kind, windows_image
from ..wine_reg import _wine_procs_by_prefix

# A stub can vanish while a store client signs in. After rendering, allow a
# shorter gap for in-game restarts and switches between executables.
HANDOFF_SECONDS = 120
RESTART_SECONDS = 10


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
        self.started = self.rendered = self.missing = None
        self.finished = False
        self.failed = False
        self.forced = False
        self.stop = threading.Event()
        self.images = {}
        self.clients = set()
        self.store_installed = False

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

    def observe(self, now, rows, tree, code, scan, roles=None):
        exact, related, helpers = roles or self.classify(rows)
        self.clients = {pid for pid, path in rows if launcher_kind(path)}
        self.launcher |= bool(self.clients)
        # A bootstrapper can start a differently named game in its install
        # directory. Only accept that child with lineage or graphics evidence.
        # A confirmed child may be reparented when the runner exits.
        retained = related & self.alive()
        candidates = (exact - self.bootstrap) | (related & tree) | retained
        # A detached game with a different name must match an explicit
        # handoff, otherwise a sibling mod manager could become a kill target.
        if self.launcher and self.base in ("playgtav.exe", "playrdr2.exe"):
            expected = self.exe.rsplit("/", 1)[0] + "/" + self.base[4:]
            candidates.update(pid for pid, path in rows
                              if pid in related and self._host_path(path) == expected)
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
        if active:
            self.missing = None
        else:
            if self.missing is None:
                self.missing = now
            elapsed = now - self.missing
            if self.forced:
                self.finished = True
            elif self.tool:
                self.finished = code is not None
            elif code is not None or (self.started is not None and self.launcher):
                # Store stubs can disappear before the client is even visible.
                # A confirmed renderer exiting normally needs no sign-in grace.
                if self.rendered is None and (self.launcher or (self.store_installed and code == 0)):
                    grace = HANDOFF_SECONDS
                elif self.launcher or (code == 0 and self.rendered is None):
                    grace = RESTART_SECONDS
                else:
                    grace = 2
                self.finished = elapsed >= grace
        return sample

    def alive(self):
        return {pid for pid, ticks in self.targets if ticks is not None and birth(pid) == ticks}

    def check_installation(self):
        # Runs in the watcher, outside the UI and launch preparation.
        self.store_installed = bool(mangohud_launchers_in_prefix(self.prefix))

    def protect_services(self):
        awaiting_client = ((self.launcher or self.store_installed) and not self.tool
                           and self.rendered is None and self.missing is not None
                           and not self.finished)
        return bool(self.before or self.failed or self.clients or awaiting_client)
