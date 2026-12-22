"""Launch timeline: which Windows programs start after Play, and when.

Store launchers (Rockstar, Ubisoft, EA) put a chain between Play and the game:
game stub → launcher → sign-in helper → the real game. The per-game launch log
gets one timeline per launch so the slow step can be seen instead of guessed.

The pre-spawn Wine snapshot distinguishes existing clients from new ones.
The worker keeps tracking the session after the diagnostic window closes.
"""

import re
import threading
import time

from ..logs import _NAGOLog
from ..programs import launcher_label
from ..prefix import _norm_prefix_path
from ..processes import _DX_APIS, _dx_scan_maps, _proc_tree_pids
from ..wine_reg import _wine_procs_by_prefix
from .windows import WindowsSession

# Give up after this long: a sign-in window can wait for the player forever.
TIMELINE_MAX_S = 240.0
# After this initial burst, use the existing two-second session checks.
TIMELINE_SETTLE_S = 10.0
# Time between samples is not proof of what caused a delay.
TIMELINE_GAP_MIN_S = 3.0


def _program(path: str) -> str:
    """Windows path from /proc ('c:\\...\\launcher.exe') → 'launcher.exe'."""
    return re.split(r"[\\/]", path)[-1]


def _display(path: str) -> str:
    family = launcher_label(path)
    return _program(path) + (f" [{family}]" if family else "")


class LaunchTimeline:
    """The events of one launch, as seconds after the Play click. No /proc
    access here: the watcher feeds it, so tests can too."""

    def __init__(self, clicked: float, spawned: float, exe: str):
        self.clicked = clicked
        self.exe = exe.lower()
        self.events: list[tuple[float, str]] = [(spawned, "NAGO started the runner")]
        self.warm: list[str] = []
        self.graphics_at = None
        self._reported = 0
        self._game_visible = False
        self.store_seen = False
        self._renderer = None
        self._longest_gap = 0.0
        self._known: set = set()      # pids already counted (or there before Play)
        self._names: set = set()

    def snapshot(self, procs) -> None:
        """Programs already in the prefix when the watch began."""
        for pid, path in procs:
            self._known.add(pid)
            name = _display(path)
            if name not in self.warm:
                self.warm.append(name)

    def observe(self, now: float, procs) -> list:
        """Record programs seen for the first time; returns their new pids.
        Repeats of a helper (browser subprocesses) are left out, but a second
        start of the game's own exe is the launcher's hand-off, so it shows."""
        fresh = []
        visible = False
        for pid, path in procs:
            name = _program(path).lower()
            visible |= name == self.exe
            if pid in self._known:
                continue
            self._known.add(pid)
            fresh.append(pid)
            self.store_seen |= bool(launcher_label(path))
            if name not in self._names:
                self._names.add(name)
                self.events.append((now, _display(path)))
            elif name == self.exe:
                self.events.append((now, f"{name} (started again)"))
        if self._game_visible and not visible:
            self.events.append((now, f"{self.exe} no longer seen in prefix"))
        self._game_visible = visible
        return fresh

    def record(self, now, rows, roles, session, sample=None):
        exact, _, helpers = roles
        visible = exact | helpers | session.alive()
        self.observe(now, [(p, path) for p, path in rows if p in visible])
        if sample:
            self.graphics(now, sample.name.decode("utf-8", "replace"), sample.api,
                          session.targets)

    def probe(self, now, session):
        """Read-only follow-up when session tracking only checks PID liveness."""
        rows = _wine_procs_by_prefix({session.prefix}, strict=True).get(session.prefix, [])
        sample = None
        # A new game PID may take several seconds to load graphics libraries.
        # Avoid rescanning maps and threads once this process has reported.
        if self._renderer and self._renderer[1] != session.targets and not session.tool:
            sample = _dx_scan_maps(session.alive(), session.base.encode())
            if sample and (sample.launcher or not sample.api):
                sample = None
        self.record(now, rows, session.classify(rows), session, sample)

    def graphics(self, now: float, program: str, api: str, targets=()) -> None:
        renderer = (program.lower(), targets)
        if renderer == self._renderer:
            return
        self._renderer = renderer
        if self.graphics_at is None:
            self.graphics_at = now
        label = dict(_DX_APIS).get(api, api)
        self.events.append((now, f"graphics up: {program} · {label} (API detected, gameplay readiness unknown)"))

    def lines(self, name: str) -> list:
        """Drain new events only. A late handoff can follow the first report."""
        if self._reported == len(self.events):
            return []
        title = "timeline update  " if self._reported else "timeline       "
        out = [f"{title}{name}, seconds after Play:"]
        for i in range(self._reported, len(self.events)):
            t, what = self.events[i]
            gap = t - self.events[i - 1][0] if i else 0
            mark = ""
            if gap >= TIMELINE_GAP_MIN_S and "runner exited" not in what:
                longest = ", longest so far" if gap > self._longest_gap else ""
                mark = f"   ({gap:.1f} s since previous event{longest})"
                self._longest_gap = max(gap, self._longest_gap)
            stamp = f"+{t - self.clicked:.1f} s"
            out.append(f"  {stamp:>9}   {what}{mark}")
        if not self._reported and self.warm:
            out.append("  already running in the prefix: " + ", ".join(self.warm))
        self._reported = len(self.events)
        return out


class LaunchTimelineWatch:
    """Mixin for LaunchController: watches one launch in the background."""

    def _stop_windows_watch(self, gid):
        session = self._windows.pop(gid, None)
        if session:
            session.stop.set()

    def _observe_timeline(self, plan, proc, clicked: float, spawned: float) -> None:
        token = _NAGOLog.launch_generation
        pfx = _norm_prefix_path(str(plan.pfx))
        previous, before = plan.prep.get("wine_before", (None, ()))
        if previous != pfx:
            _NAGOLog.session("[warn] No matching pre-launch snapshot. Tracking runner only.")
            return
        gid = plan.game["id"]
        name = plan.game.get("name") or _program(plan.game["exe_path"])
        session = WindowsSession(plan.game, plan.pfx, before, proc)
        tl = LaunchTimeline(clicked, spawned, session.base)
        tl.snapshot(before)
        self._windows[gid] = session
        if gid in self._dx_watch:
            self._dx_watch[gid]["session"] = session

        def run():
            settled = False
            collecting = True
            runner_gone = False
            next_probe = 0.0

            def report():
                nonlocal collecting
                lines = tl.lines(name)
                if lines:
                    try:
                        self._timeline_result.emit(token, lines)
                    except RuntimeError:
                        collecting = False  # Qt receiver was destroyed

            try:
                session.check_installation()
                while not session.stop.is_set():
                    now = time.monotonic()
                    code = proc.poll()
                    if collecting and now - clicked >= TIMELINE_MAX_S:
                        collecting = False
                        if tl.graphics_at is None:
                            tl.events.append((now, "timing window ended without a confirmed game renderer"))
                        report()
                    # Keep session decisions on the original schedule. Extra
                    # prefix samples below never update targets or API state.
                    passive = settled and session.alive() and not session.forced
                    if passive:
                        # Only store launches need extra scans beyond the first minute.
                        store = session.launcher or session.store_installed or tl.store_seen
                        if collecting and now >= next_probe and (store or now - spawned < 60):
                            try:
                                tl.probe(now, session)
                                report()
                            except Exception as exc:
                                # Diagnostic failures must not disable verified termination.
                                _NAGOLog.session(f"[warn] Timeline sample skipped for {name}: {exc}")
                            next_probe = now + (4 if now - spawned < 60 else 10)
                        session.stop.wait(2)
                        continue
                    rows = _wine_procs_by_prefix({pfx}, strict=True).get(pfx, [])
                    roles = session.classify(rows)
                    _, related, _ = roles
                    tree = _proc_tree_pids(session.runner_pid) if related and code is None else set()
                    sample = session.observe(now, rows, tree, _dx_scan_maps, roles)
                    if collecting:
                        tl.record(now, rows, roles, session, sample)
                        if code is not None and not runner_gone:
                            runner_gone = True
                            tl.events.append((now, f"runner exited after {now - clicked:.1f} s"))
                        if tl.graphics_at is not None or now - spawned >= 10 or code is not None:
                            report()
                    settled = (not collecting or
                               (tl.graphics_at is not None and now - tl.graphics_at >= TIMELINE_SETTLE_S))
                    # A game that outlives its runner is still being played.
                    if code is not None and not session.alive():
                        return
                    session.stop.wait(2 if settled else (0.5 if now - spawned < 15 else 1.0))
                if collecting:
                    report()
            except Exception as exc:
                session.failed = True
                _NAGOLog.session(f"[warn] Windows monitoring failed for {name}: {exc}")

        try:
            threading.Thread(target=run, name="nago-launch-timeline", daemon=True).start()
        except RuntimeError:
            session.failed = True
            raise

    def _store_timeline(self, token: int, lines) -> None:
        for line in lines:
            _NAGOLog.session(line)
        if token == _NAGOLog.launch_generation:
            for line in lines:
                _NAGOLog.launch(line)
            self.launch_notes_changed.emit()
