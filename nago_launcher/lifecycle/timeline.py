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
from ..prefix import _norm_prefix_path
from ..processes import _DX_APIS, _dx_scan_maps, _proc_tree_pids
from ..wine_reg import _wine_procs_by_prefix
from .windows import WindowsSession

# Give up after this long: a sign-in window can wait for the player forever.
TIMELINE_MAX_S = 240.0
# After the renderer is seen, keep watching briefly for late helpers.
TIMELINE_SETTLE_S = 10.0
# Mark the longest wait only when it stands out.
TIMELINE_GAP_MIN_S = 3.0


def _program(path: str) -> str:
    """Windows path from /proc ('c:\\...\\launcher.exe') → 'launcher.exe'."""
    return re.split(r"[\\/]", path)[-1]


class LaunchTimeline:
    """The events of one launch, as seconds after the Play click. No /proc
    access here: the watcher feeds it, so tests can too."""

    def __init__(self, clicked: float, spawned: float, exe: str):
        self.clicked = clicked
        self.exe = exe.lower()
        self.events: list[tuple[float, str]] = [(spawned, "NAGO started the runner")]
        self.warm: list[str] = []
        self.graphics_at = None
        self.ended = ""
        self._known: set = set()      # pids already counted (or there before Play)
        self._names: set = set()

    def snapshot(self, procs) -> None:
        """Programs already in the prefix when the watch began."""
        for pid, path in procs:
            self._known.add(pid)
            name = _program(path)
            if name not in self.warm:
                self.warm.append(name)

    def observe(self, now: float, procs) -> list:
        """Record programs seen for the first time; returns their new pids.
        Repeats of a helper (browser subprocesses) are left out, but a second
        start of the game's own exe is the launcher's hand-off, so it shows."""
        fresh = []
        for pid, path in procs:
            if pid in self._known:
                continue
            self._known.add(pid)
            fresh.append(pid)
            name = _program(path)
            if name not in self._names:
                self._names.add(name)
                self.events.append((now, name))
            elif name == self.exe:
                self.events.append((now, f"{name} (started again)"))
        return fresh

    def graphics(self, now: float, program: str, api: str) -> None:
        if self.graphics_at is None:
            self.graphics_at = now
            label = dict(_DX_APIS).get(api, api)
            self.events.append((now, f"graphics up: {program} · {label} (API detected, gameplay readiness unknown)"))

    def lines(self, name: str) -> list:
        """The launch-log lines: one per event, longest wait marked."""
        out = [f"timeline       {name}, seconds after Play:"]
        gaps = [(b[0] - a[0], i + 1) for i, (a, b) in enumerate(zip(self.events, self.events[1:]))]
        longest = max(gaps, default=(0.0, -1))
        for i, (t, what) in enumerate(self.events):
            mark = (f"   ← longest wait, {longest[0]:.1f} s"
                    if i == longest[1] and longest[0] >= TIMELINE_GAP_MIN_S else "")
            stamp = f"+{t - self.clicked:.1f} s"
            out.append(f"  {stamp:>9}   {what}{mark}")
        if self.warm:
            out.append("  already running in the prefix: " + ", ".join(self.warm))
        if self.ended:
            out.append(f"  {self.ended}")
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
            logged = False
            runner_exit = None
            try:
                session.check_installation()
                while not session.stop.is_set():
                    now = time.monotonic()
                    code = proc.poll()
                    if code is not None and runner_exit is None:
                        runner_exit = now
                        tl.events.append((now, f"runner exited after {now - clicked:.1f} s"))
                    # Once identified, a live game needs only a stat check.
                    # Resume discovery on disappearance, including rapid restarts.
                    if logged and session.alive() and not session.forced:
                        session.stop.wait(2)
                        continue
                    rows = _wine_procs_by_prefix({pfx}, strict=True).get(pfx, [])
                    roles = session.classify(rows)
                    exact, related, helpers = roles
                    tree = _proc_tree_pids(session.runner_pid) if related and code is None else set()
                    sample = session.observe(now, rows, tree, _dx_scan_maps, roles)
                    if not logged:
                        visible = exact | helpers | session.alive()
                        tl.observe(now, [(p, path) for p, path in rows if p in visible])
                        if sample:
                            tl.graphics(now, sample.name.decode("utf-8", "replace"), sample.api)
                        settled = tl.graphics_at is not None and now - tl.graphics_at >= TIMELINE_SETTLE_S
                        if settled or runner_exit is not None or now - clicked >= TIMELINE_MAX_S:
                            if runner_exit is None and tl.graphics_at is None:
                                tl.ended = "timing window ended without a confirmed game renderer"
                            self._timeline_result.emit(token, tl.lines(name))
                            logged = True
                    if runner_exit is not None:
                        return
                    session.stop.wait(2 if logged else (0.5 if now - spawned < 15 else 1.0))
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
