"""Running an installer/exe inside a game's Wine prefix, and Steam post-exit commands."""

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from PyQt6.QtCore import pyqtSignal

from .logs import _NAGOLog, _prefix_run_bridge
from .display import _join_shell
from .threads import _NAGOThread
from .processes import (
    _kill_wineserver_for_prefix_async, _nago_entries_running_in_prefix,
)
from .wine_reg import _scale_in_worker


# Copies a program's output to NAGO. Once NAGO is gone it reads on into nothing.
_RELAY = """import os
heard = True
while data := os.read(0, 65536):
    while heard and data:
        try:
            data = data[os.write(1, data):]
        except OSError:
            heard = False
"""


def run_logged(cmd, *, env, on_line, cwd=None, on_proc=None) -> int:
    """Run a program, pass on each line it prints and return its exit code.

    The output goes through a small process that outlives NAGO. Straight
    into NAGO's own pipe, an installer died at its next line of output when NAGO
    was closed. A pipe and not a file, because Wine programs can end before the
    ones they started: the output ends only when the last of them is gone."""
    ours, theirs = os.pipe()
    try:
        relay = subprocess.Popen([sys.executable, "-I", "-S", "-c", _RELAY],
                                 stdin=ours, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, errors="replace",
                                 start_new_session=True)
        try:
            proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=theirs,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except BaseException:
            os.close(theirs)
            theirs = -1
            relay.communicate()
            raise
    finally:
        for fd in (ours, theirs):
            if fd >= 0:
                os.close(fd)
    if on_proc is not None:
        on_proc(proc)
    # Keep ownership until exit even if output capture breaks. A
    # failure signal releases the prefix and may start DPI recovery.
    try:
        with relay.stdout as lines:
            for line in lines:
                on_line(line.rstrip())
        relay.wait()
    except (OSError, RuntimeError) as exc:
        _NAGOLog.session(f"[warn] prefix output unavailable: {type(exc).__name__}")
    finally:
        proc.wait()
    return proc.returncode


class _RunInPrefixWorker(_NAGOThread):
    """Runs an arbitrary .exe/.msi/.bat/.cmd inside a Wine prefix via umu —
    or via the system `wine` when native_wine is set (System Wine entries).
    `umu_bin` is whichever runner windows_runner picked; the
    command shapes are the same except for batch files (see run()).
    `returncode` holds the process exit code once it ends on its own.
    Shared engine for GameDialog's Run in Prefix button and the game card's
    right-click 'Run File in Prefix' menu item — one class, two entry
    points, so the two never drift apart in behavior."""
    finished_ok = pyqtSignal()
    failed      = pyqtSignal(str)
    cancelled   = pyqtSignal()

    def __init__(self, umu_bin, exe_path, env, cwd, native_wine=False,
                 pre_dpi: int = 0, pfx: str = "", detect_install: bool = False):
        super().__init__()
        self._native_wine = native_wine
        self.returncode   = None
        self._umu_bin   = umu_bin
        self._exe_path  = exe_path
        self.program    = Path(exe_path).name
        self._env       = env
        self._cwd       = cwd
        self._proc      = None
        self._cancelled = False
        # Optional pre/post steps, all on THIS thread (they used to block the
        # dialog): pre_dpi > 0 applies the scaling the UI thread couldn't do
        # instantly (a busy prefix is waited on, a brand-new one is built and
        # set through Wine — wine_reg._scale_in_worker); detect_install snapshots the
        # prefix before the run and works out what got installed after it.
        self._pre_dpi        = int(pre_dpi or 0)
        self._pfx            = pfx
        self._detect_install = detect_install
        self.dpi_set_ok      = False
        self.pre_exes: set   = set()
        self.pre_uninstall: set = set()
        self.install_result: "dict | None" = None

    def _log(self, msg: str):
        _NAGOLog.prefix_run(msg)
        _prefix_run_bridge.line_ready.emit(msg)

    def _set_proc(self, proc):
        self._proc = proc
        if self._cancelled:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass

    def _finish(self):
        """Emit the end signal, running install detection first on success."""
        from .install_detect import compute_install_result
        if self._cancelled:
            self.cancelled.emit()
            return
        if self._detect_install and self._pfx:
            try:
                self.install_result = compute_install_result(
                    self._pfx, self.pre_exes, self.pre_uninstall)
            except Exception as exc:
                self._log(f"[warn] Install detection failed: {type(exc).__name__}")
                self.install_result = None
        self.finished_ok.emit()

    def terminate_now(self):
        """Force-kill the running process group + this prefix's
        wineserver. Called from the UI thread (a button click or menu
        action), so only touches OS-level process state directly — no Qt
        objects — and fires the wineserver kill on a background thread
        rather than blocking on it, since that call has a 5-second timeout
        that would otherwise freeze the window. Same two-part kill as the
        main game's Force Terminate: wineserver deliberately detaches from
        the process group, so killpg() alone can't be trusted to take it
        down."""
        self._cancelled = True
        if self._proc is not None:
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        # log_fn routes to the prefix-run buffer specifically, not launch —
        # this worker has no concept of the main launch log, and the
        # buffer/bridge pair here matches what _prefix_run_log_header()
        # already does for every other line in this stream. No game-name
        # baking needed (unlike Force Terminate's case): this buffer only
        # clears on an explicit manual Clear click, never automatically on
        # a new run, so the line lands nested under the banner already
        # printed for this run when it started.
        def _log_fn(msg):
            _NAGOLog.prefix_run(msg)
            _prefix_run_bridge.line_ready.emit(msg)
        # The sweep kills EVERYTHING in the prefix. With a game (or another
        # Utility) running there, that used to take it down too — stopping a
        # file you ran next to a game closed the game. The killpg above
        # already ended this run's own process tree; stop there.
        _others = _nago_entries_running_in_prefix(self._env.get("WINEPREFIX", ""))
        if _others:
            _log_fn(f"[stop] prefix sweep skipped — still running in this prefix: "
                    f"{', '.join(_others)}")
            return
        _kill_wineserver_for_prefix_async(self._env.get("WINEPREFIX", ""), log_fn=_log_fn)

    def run(self):
        from .install_detect import _scan_prefix_exes, _scan_uninstall_keys
        try:
            if self._cancelled:
                self.cancelled.emit()
                return
            if self._pre_dpi:
                self.dpi_set_ok = _scale_in_worker(self._umu_bin, self._env, self._pfx,
                                                   self._pre_dpi, on_proc=self._set_proc,
                                                   log=self._log,
                                                   native_wine=self._native_wine)
                self._proc = None
                if self._cancelled:
                    self.cancelled.emit()
                    return
            if self._detect_install and self._pfx:
                self.pre_exes = _scan_prefix_exes(self._pfx)
                self.pre_uninstall = set(_scan_uninstall_keys(self._pfx))
            suffix = Path(self._exe_path).suffix.lower()
            if suffix == ".msi":
                # MSI installers must go through msiexec, not direct exec
                cmd = [self._umu_bin, "msiexec", "/i", self._exe_path]
                _interactive = False
            elif suffix in (".bat", ".cmd"):
                # Batch files: hand the raw path to umu and let Proton's
                # launcher invoke it (via Windows `start`), which spawns a
                # real interactive cmd console. Do NOT use `cmd.exe /c` —
                # /c runs non-interactively and exits, which starves
                # interactive scripts (choice/pause/set /p) of input and
                # makes menu installers fall straight through to their exit
                # branch. This restores the pre-cmd.exe behaviour that
                # worked.
                if self._native_wine:
                    # Plain Wine equivalent of what Proton does with a batch
                    # file (hand it to the shell launcher): `start` opens a
                    # real console; /wait keeps us attached until it closes;
                    # /unix accepts the Linux path as-is.
                    cmd = [self._umu_bin, "start", "/wait", "/unix", self._exe_path]
                else:
                    cmd = [self._umu_bin, self._exe_path]
                _interactive = True
            else:
                cmd = [self._umu_bin, self._exe_path]
                _interactive = False

            if _interactive:
                # Interactive batch installers (choice/pause/set /p) need a
                # real console. Piping stdout/stderr suppresses Wine's cmd
                # window and starves choice of keyboard input, which makes
                # such scripts fall straight through to their exit branch.
                # So for .bat/.cmd we DON'T pipe — Wine renders its own
                # interactive cmd console. Trade-off: output isn't streamed
                # into the in-app Run-in-Prefix log for this case.
                _NAGOLog.prefix_run("[interactive batch — running in Wine's cmd console]")
                _prefix_run_bridge.line_ready.emit(
                    "[interactive batch — running in Wine's cmd console]")
                proc = subprocess.Popen(
                    cmd,
                    env=self._env,
                    cwd=self._cwd,
                    start_new_session=True,
                )
                self._set_proc(proc)
                proc.wait()
                self.returncode = proc.returncode
                self._finish()
                return

            self.returncode = run_logged(cmd, env=self._env, cwd=self._cwd,
                                         on_proc=self._set_proc, on_line=self._log)
            self._finish()
        except Exception as e:
            if self._cancelled:
                self.cancelled.emit()
            else:
                self.failed.emit(str(e))


def _fire_steam_exit_post_cmd_async(post_exit_cmd: str, identifier: str = "",
                                    hdr_restore_cmd: str = ""):
    """Fire the user's post-exit command, plus this launch's HDR restore when
    it has one, for a Steam game that just exited (normal exit OR Force
    Terminate — both route through the same poll-loop cleanup).

    hdr_restore_cmd comes from LaunchController._release_hdr: it is "" unless this
    entry has HDR ticked, NAGO switched a monitor into HDR for it, and no other
    HDR game still needs the monitor. A Steam game without NAGO's HDR toggle
    therefore leaves the display alone on exit — it used to switch every
    HDR-capable monitor off on every Steam exit, which dropped an HDR desktop
    to SDR after any Steam game.

    Runs on a daemon thread so a slow shell can never touch the poll loop.

    identifier: the Steam appid, baked into every log line so the log says
    which game it was for. Logs even when there's nothing to fire."""
    _tag = f"[steam-exit appid={identifier}]" if identifier else "[steam-exit]"
    def _work():
        cmd = _join_shell(post_exit_cmd, hdr_restore_cmd)
        if not cmd:
            _NAGOLog.launch(f"{_tag} nothing to fire (no post-exit cmd, no HDR to restore)")
            return
        try:
            subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL)  # output → Terminal tab
            _hdr_note = "  (includes HDR restore)" if hdr_restore_cmd else ""
            _NAGOLog.launch(f"{_tag} post-exit cmd started: {cmd}{_hdr_note}")
        except Exception as e:
            _NAGOLog.launch(f"{_tag} [error] post-exit command failed: {e}  cmd={cmd}")
    threading.Thread(target=_work, daemon=True).start()
