"""Launch timeline: which Windows programs start after Play, and when.

Store launchers (Rockstar, Ubisoft, EA) put a chain between Play and the game:
game stub → launcher → sign-in helper → the real game. The per-game launch log
gets one timeline per launch so the slow step can be seen instead of guessed.

Watched by prefix (WINEPREFIX in /proc), not by NAGO's process tree: a
launcher that was already running hands the game off from its own session,
which the tree would miss. Programs already running in the prefix at Play are
listed apart, since a warm launcher shortens the chain.
"""

import os
import re
import threading
import time

from ..logs import _NAGOLog
from ..prefix import _norm_prefix_path
from ..processes import _DX_APIS, _dx_scan_maps
from ..wine_reg import _wine_procs_by_prefix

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
            self.events.append((now, f"graphics up: {program} · {label}"))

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

    def _observe_timeline(self, plan, proc, clicked: float, spawned: float) -> None:
        token = _NAGOLog.launch_generation
        pfx = _norm_prefix_path(str(plan.pfx))
        exe = (plan.game.get("exe_path") or "").strip()
        name = plan.game.get("name") or _program(exe)
        tl = LaunchTimeline(clicked, spawned, _program(exe))

        def procs():
            return _wine_procs_by_prefix({pfx}).get(pfx, [])

        def run():
            try:
                tl.snapshot(procs())
                ours: set = set()       # pids that started after Play
                settle_at = None
                exe_b = tl.exe.encode()
                while True:
                    now = time.monotonic()
                    ours.update(tl.observe(now, procs()))
                    ours = {p for p in ours if os.path.exists(f"/proc/{p}")}
                    if tl.graphics_at is None and ours:
                        sample = _dx_scan_maps(ours, exe_b)
                        # A store launcher draws with the GPU too: only a
                        # program that isn't one counts as the game.
                        if sample and sample.api and not sample.launcher:
                            tl.graphics(now, sample.name.decode("utf-8", "replace"),
                                        sample.api)
                            settle_at = now + TIMELINE_SETTLE_S
                    if settle_at is not None and now >= settle_at:
                        break
                    if proc.poll() is not None:
                        tl.ended = f"runner exited after {now - clicked:.1f} s"
                        break
                    if now - clicked >= TIMELINE_MAX_S:
                        tl.ended = (f"stopped watching after {TIMELINE_MAX_S:.0f} s"
                                    " (no game renderer seen yet)")
                        break
                    time.sleep(0.5 if now - spawned < 15 else 1.0)
                self._timeline_result.emit(token, tl.lines(name))
            except RuntimeError:
                pass  # page gone (app quitting)
            except Exception as e:
                _NAGOLog.session(f"[warn] launch timeline failed for {name}: {e}")

        threading.Thread(target=run, name="nago-launch-timeline", daemon=True).start()

    def _store_timeline(self, token: int, lines) -> None:
        for line in lines:
            _NAGOLog.session(line)
        if token == _NAGOLog.launch_generation:
            for line in lines:
                _NAGOLog.launch(line)
            self.launch_notes_changed.emit()
