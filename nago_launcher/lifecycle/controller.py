"""Game launch coordination, worker ownership and lifecycle events."""

import os
import shlex
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal, Qt, QTimer

from ..config import get_setting
from ..common import NAGO_HOME, UTIL_NOUN
from ..logs import _NAGOLog, log_command, log_env
from ..db import db_con
from ..gog import _parse_upscale_crop, _upscaler_log_pump, COMET_PORT
from ..widgets_base import NAGOMessageBox
from ..prefix import _set_pdeathsig_sigterm, locked_folder_warnings, slugify
from ..optiscaler import optiscaler_sweep_stale
from ..display import _HDR_HOLDERS, _join_shell, invalidate_display_probe
from ..tools import _umu_mark
from ..processes import _proc_tree_pids
from ..wine_reg import _restore_tool_dpi
from ..launch_build import fill_plan, new_plan
from ..runners import LaunchAbort, game_runner, nwjs_path
from .auto_open import AutoOpen
from .backups import ExitBackups
from .graphics import GraphicsDetection
from .monitor import SessionMonitor
from .termination import Termination
from .timeline import LaunchTimelineWatch


class LaunchController(SessionMonitor, Termination, GraphicsDetection, ExitBackups,
                       LaunchTimelineWatch, AutoOpen, QObject):
    """Own session state for one grid. The parent widget only hosts modal prompts."""

    status_message = pyqtSignal(str)
    status_warning = pyqtSignal(str)   # same bar, in amber: something to fix
    launch_notes_changed = pyqtSignal()   # the Game log's head gained lines
    _clash_result = pyqtSignal(int, str, object)
    _umu_started = pyqtSignal(object)
    _timing_result = pyqtSignal(int, str)
    _timeline_result = pyqtSignal(int, object)   # token, launch-log lines
    game_launched  = pyqtSignal(str)   # emitted after a game process starts, carries log path
    prefix_exited  = pyqtSignal(str)   # actual Windows session path, even after edits
    game_exited    = pyqtSignal(int)   # a Popen-tracked game/tool process ended (its id)
    running_changed = pyqtSignal()     # the set from running_ids() changed (sidebar dots)
    # Graphics API hint: a scan thread's final answer (gid, watch).
    _dx_result     = pyqtSignal(int, object)
    state_changed = pyqtSignal(int, bool, bool)  # id, running, preparing
    playtime_changed = pyqtSignal(int, int)
    backup_changed = pyqtSignal(int, str)
    graphics_changed = pyqtSignal(int, str, str, str)
    settings_requested = pyqtSignal(str)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self.peer = None  # The other grid shares Wine prefixes and HDR ownership.
        self._entries = {}  # Launch snapshots survive edits and card rebuilds.
        # Track which games are currently running.
        # Maps game_id -> (subprocess.Popen, post_exit_cmd_string).
        # A QTimer polls every 2 seconds to clean up entries whose process exited
        # and to fire the post-exit hook command.
        self._running_games: dict[int, tuple] = {}
        self._auto_opened = {}  # gid -> info, launchers NAGO opened by itself
        self._windows = {}  # gid -> WindowsSession, independent of the runner lifetime
        # comet processes keyed by game id, parallel to _running_games in the
        # same way _tool_dpi_restore is. NOT folded into the _running_games
        # tuple: that tuple is destructured positionally at several sites and a
        # missed unpack throws at runtime, in the launch path.
        #
        # Tracking is required because comet's --quit is NOT reliable. Its idle
        # check is `active_clients == 0 && ever_connected` (comet main.rs:354),
        # and ever_connected is only set inside the accept branch (line 374) —
        # so if the game never connects (crash before Galaxy SDK init, a title
        # that doesn't use the SDK, a Proton failure), comet loops forever
        # holding port 9977. start_new_session=True detaches it from NAGO's
        # process group, so quitting NAGO would not collect it either.
        self._comet_procs: dict[int, object] = {}
        # OptiScaler left in a game folder by a run NAGO didn't see end (crash,
        # NAGO closed mid-game): taken out once that prefix is idle.
        try:
            optiscaler_sweep_stale()
        except Exception as e:
            _NAGOLog.session(f"[warn] OptiScaler cleanup sweep failed: {e}")
        # gid → (umu_bin, env) for running tools that launched with a DPI
        # override — consumed by the exit poll to restore LogPixels.
        self._tool_dpi_restore: dict[int, tuple] = {}
        # gid → leftover-service watch state (see _watch_leftover_services).
        self._svc_watch: dict[int, dict] = {}
        # Games whose launch prep (phase 1) is in flight — blocks double-launch
        # between the Play click and the actual Popen in phase 2.
        self._launching_games: set = set()
        self._poll_errors = set()
        # Maps game_id -> _LaunchPrepWorker while phase-1 prep runs.
        self._launch_prep_workers: dict[int, object] = {}
        # Play-click time per gid, for the 'NAGO prep' line in the launch log.
        self._launch_clicked: dict[int, float] = {}
        # HDR holders: game_id -> the restore command its launch owns. The
        # module-level _HDR_HOLDERS, aliased (not copied) so the Library and
        # Tools pages share it — a game on one page must keep the monitor in
        # HDR while a tool on the other exits. Released via _release_hdr.
        self._hdr_games: dict[int, str] = _HDR_HOLDERS
        self._auto_bk_workers: dict[int, list] = {}  # gid → [worker, ...] kept alive until done
        # Track Steam-type games separately. Popen exits immediately after handing
        # off the steam:// URL, so we watch SteamAppId in /proc.
        # Maps appid_str -> (game_id, post_exit_cmd_string, launched_at_monotonic).
        self._steam_watched: dict[str, tuple] = {}
        # Track Steam app IDs independently of cards. Rebuilding the grid resets card
        # state and must not hide a subsequent game exit.
        self._steam_seen: set = set()
        # appid -> pids last seen carrying it, and when the full /proc scan
        # last ran (see the Steam part of _poll_running_games).
        self._steam_pids: dict = {}
        self._steam_scan_at = 0.0
        # Maps game_id -> monotonic start time for playtime tracking.
        # Populated on launch, consumed on process exit to accumulate minutes.
        self._session_starts: dict[int, float] = {}
        # Minutes of the CURRENT session already written to the DB by a
        # checkpoint (see _flush_playtime), so the exit only adds the rest.
        self._session_credited: dict[int, int] = {}
        self._unsaved_playtime: list = []   # (gid, minutes to add, session minutes)
        self._pt_checkpoint_at = time.monotonic()
        # Graphics API hint: gid -> scan state while a running game is being
        # checked (see _dx_arm).
        self._dx_watch: dict[int, dict] = {}
        self._umu_started.connect(_umu_mark, Qt.ConnectionType.QueuedConnection)
        self._timing_result.connect(self._store_timing)
        self._timeline_result.connect(self._store_timeline)
        self._dx_result.connect(self._dx_complete)
        # Duplicate-name check (case_clash.py): one per launch, off the UI
        # thread. The token drops a result that lands after a newer launch.
        self._clash_result.connect(self._clash_store)
        # Maps game_id -> upscaler subprocess.Popen (killed when game exits).
        self._upscale_procs: dict[int, object] = {}
        self._upscaler_worker = None   # _UpscalerLaunchWorker, if one is running
        self._steam_exit_workers: set = set()    # keeps per-exit Steam playtime workers alive until done
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_running_games)
        self._poll_timer.timeout.connect(self._notify_running)   # after the poll's own work
        self._running_sig: frozenset = frozenset()

    def tracked_ids(self) -> set:
        """Include Steam handoffs even while the game is waiting for an update."""
        return set(self._running_games) | {entry[0] for entry in self._steam_watched.values()}

    def preparing(self, gid: int) -> bool:
        return gid in self._launching_games

    def busy(self, gid: int) -> bool:
        return self.preparing(gid) or gid in self.tracked_ids()

    def forget(self, gid: int):
        """Clean up remaining state after removal of an idle entry."""
        self._entries.pop(gid, None)
        self._running_games.pop(gid, None)
        self._stop_windows_watch(gid)
        self._dx_watch.pop(gid, None)
        self._stop_comet(gid)
        _dpi_info = self._tool_dpi_restore.pop(gid, None)
        if _dpi_info:
            threading.Thread(target=_restore_tool_dpi,
                             args=_dpi_info, daemon=True).start()
        for appid in [a for a, e in self._steam_watched.items() if e[0] == gid]:
            self._steam_watched.pop(appid, None)
            self._steam_seen.discard(appid)
            self._steam_pids.pop(appid, None)
        self._notify_running()

    def shutdown(self):
        """Leave games alive, credit elapsed playtime and release launcher helpers.
        Returns the threads still stopping comet, which quitting waits for."""
        self._poll_timer.stop()
        try:
            self.flush_all_playtime(final=True)
            self._save_unsaved_playtime()
        except Exception as exc:
            _NAGOLog.session(f"[warn] playtime flush on quit failed: {exc}")
        for gid in list(self._windows):
            self._stop_windows_watch(gid)
        reapers = [self._stop_comet(gid, urgent=True) for gid in list(self._comet_procs)]
        return [t for t in reapers if t is not None]

    def launch(self, game: dict):
        # Run blocking display probes and user commands in _LaunchPrepWorker. Its ready
        # signal resumes the launch on the Qt main thread.
        from ..launch import _LaunchPrepWorker
        gid = game.get("id")
        if self.busy(gid):
            # Report which tracker blocked the launch in the log and status bar.
            if gid in self._running_games:
                _why = "NAGO still has it marked as running"
            elif gid in self._launching_games:
                _why = "a launch is already in progress"
            else:
                _why = "Steam reports it as running"
            # Session log, NOT launch: _log_launch() calls clear_launch() at
            # the start of every real launch, so a refusal recorded there would
            # be wiped by the next successful launch and, until then, would sit
            # inside a "Last Launch" record describing a different game. A
            # refusal is a session-level event. The [warn] tag also mirrors it
            # to stderr, so it survives even if the app aborts.
            _NAGOLog.session(
                f"[warn] launch refused — '{game.get('name', gid)}' (id {gid}): {_why}")
            self.status_message.emit(
                f"{game.get('name', 'Game')} won't start — {_why}. "
                f"Use Force Terminate to clear it.")
            return
        self._auto_opened.pop(gid, None)   # opened by hand now
        # Check runners and resolve prompts before changing HDR or running user commands.
        # Cancellation must leave the display untouched.
        clicked = time.monotonic()
        try:
            _pre_notes = self._preflight_launch(game)
            if _pre_notes is None:
                return
            self._launching_games.add(gid)
            self._launch_clicked[gid] = clicked
            self.state_changed.emit(gid, False, True)
            opening = self._launcher_opening(game)
            self.status_message.emit(f"Launching {game['name']}…" if opening is None else
                                     f"{game['name']} starts once {opening[0]} is up…")
            # Clear the log before the worker starts so its warnings survive into phase 2.
            _NAGOLog.clear_launch()
            for _ln in _pre_notes:
                _NAGOLog.launch(_ln)
            # Claim the monitor before prep can switch it: while this launch is
            # in prep, another HDR game exiting must not restore SDR underneath
            # it. Same condition prep uses for _hdr_will_fire. The real restore
            # command is merged in by phase 2.
            if game.get("hdr_enabled") and not game.get("upscale_enabled"):
                self._hdr_games.setdefault(gid, "")
            worker = _LaunchPrepWorker(game, config=dict(self.config), parent=self)
            worker.launcher_opening = opening
            worker.ready.connect(self._launch_game_phase2)
            # Second, independent net under phase 2's finally.
            #
            # Phase 2 only runs if `ready` is delivered. Any path where it isn't
            # (an exception in run() outside its try blocks, or teardown between
            # `ready` being queued and delivered) would leak the gid in
            # _launching_games — every later Play hits the guard above and does
            # nothing until restart — and leak the HDR claim made above, leaving
            # the monitor in HDR. `finished` fires however the thread ended; see
            # _on_prep_finished for how it tells "phase 2 never ran" apart.
            worker.finished.connect(lambda g=gid, w=worker: self._on_prep_finished(g, w))
            worker.finished.connect(worker.deleteLater)
            self._launch_prep_workers[gid] = worker
            worker.start()
        except Exception as exc:
            failed_worker = self._launch_prep_workers.pop(gid, None)
            if failed_worker is not None:
                failed_worker.deleteLater()
            self._launching_games.discard(gid)
            self._launch_clicked.pop(gid, None)
            self.state_changed.emit(gid, False, False)
            self._abort_launch(gid, None)
            self._report_launch_error(game, exc, None)

    def _on_prep_finished(self, gid: int, worker) -> None:
        """Safety net for a prep worker whose `ready` never reached phase 2.

        Phase 2 pops its worker from _launch_prep_workers as its first act, so
        the worker still being mapped to this gid means phase 2 never ran for
        it: undo the launch guard and the HDR claim. The identity check keeps
        a late `finished` from a previous launch away from a NEW launch of the
        same game that has already registered its own worker."""
        if self._launch_prep_workers.get(gid) is not worker:
            return
        self._launch_prep_workers.pop(gid, None)
        self._launching_games.discard(gid)
        self._launch_clicked.pop(gid, None)
        self.state_changed.emit(gid, False, False)
        self.status_message.emit("Launch preparation failed")
        _NAGOLog.session(f"[warn] launch prep for game {gid} ended without starting it")
        _restore = self._release_hdr(gid, "launch prep failed")
        if _restore:
            self._run_hdr_restore(_restore, "launch prep failed — back to SDR")

    def _release_hdr(self, gid: int, why: str = "") -> str:
        """Drop gid's HDR claim and return the restore command to run NOW.

        Returns "" when there is nothing to run: gid held no claim, its
        launch switched nothing (every monitor was already in HDR), or
        another HDR game is still running. In that last case gid's restore
        command is handed to a remaining holder instead of being dropped, so
        whichever HDR game exits last puts the display back. Without the
        hand-over, a second game that found the monitor already in HDR
        (switched by the first) would own nothing, and if the first exited
        first nobody would ever restore SDR.

        The caller runs the command — native exits Popen it, Steam exits fold
        it into the post-exit shell — so this never blocks."""
        if gid not in self._hdr_games:
            return ""
        cmd = self._hdr_games.pop(gid, "") or ""
        _why = f" ({why})" if why else ""
        if self._hdr_games:
            if cmd:
                _heir = next(reversed(self._hdr_games))
                self._hdr_games[_heir] = _join_shell(self._hdr_games[_heir], cmd)
                _NAGOLog.launch(f"HDR restore    deferred{_why} — another HDR game is "
                                f"still running (handed to game {_heir})")
            return ""
        if not cmd:
            _NAGOLog.launch(f"HDR restore    nothing to undo{_why} — the display was "
                            f"already in HDR before the launch")
        return cmd

    @staticmethod
    def _run_hdr_restore(cmd: str, note: str) -> None:
        """Run an HDR restore command detached and log it."""
        try:
            subprocess.Popen(cmd, shell=True)  # output → Terminal tab
            invalidate_display_probe()
            _NAGOLog.launch(f"HDR restore    {note}")
        except Exception as e:
            _NAGOLog.launch(f"[error] HDR restore failed: {e}")

    def _preflight_launch(self, game: dict) -> "list[str] | None":
        """Main-thread checks that can stop a launch, run BEFORE prep.

        Returns None to abort (the user has already been told why), or a list
        of lines for this launch's record. Nothing here changes the display,
        runs the pre-launch command or starts comet — that is exactly why it
        runs first: an abort here leaves nothing to undo.

        launch_build repeats the umu / Wine / Steam checks as a backstop
        (something could vanish while prep runs); phase 2's _abort_launch
        undoes HDR, comet and tool DPI on those rare paths.

        Abort reasons go to the SESSION log: the launch record belongs to the
        previous successful launch and isn't touched by a launch that never
        started."""
        notes: list[str] = []
        gname = game.get("name", "?")
        gtype = game.get("game_type")

        nwjs = nwjs_path(game, self.config)
        # Ticked but unusable: ASK rather than silently reroute. The user
        # chose NW.js for this game, so quietly launching it under Proton
        # would look like the choice was ignored — and the cause (a moved
        # folder, a cleared path, a lost execute bit) is invisible unless
        # someone reads the launch log.
        #
        # Default button is "Run under Proton" so Enter always ends in the
        # game starting; the dialog can delay a launch but never block it.
        # The second option unticks this game's own flag (see below), so
        # the question is asked at most once per game and the entry stops
        # claiming NW.js the moment the user declines.
        if gtype != "steam" and game.get("use_nwjs") and not nwjs:
            _nwjs_cfg_path = (get_setting("nwjs_path", self.config) or "").strip()
            _nw_why = ("no runtime is set in Settings" if not _nwjs_cfg_path
                       else f"not found at:\n{_nwjs_cfg_path}"
                       if not Path(_nwjs_cfg_path).is_file()
                       else f"not executable:\n{_nwjs_cfg_path}")
            _nw_dlg = NAGOMessageBox(
                "warning", "NW.js runtime unavailable",
                f"{game['name']} is set to run through the NW.js runtime, "
                f"but {_nw_why}.\n\n"
                f"It can run under Proton instead \u2014 the game's prefix and "
                f"Compatibility settings apply as normal.",
                self.parent(), buttons=("Open Settings", "Run under Proton"),
                default_button="Run under Proton",
                checkbox_label="Stop using NW.js for this game")
            _nw_dlg.exec()
            # Unticks THIS game's flag rather than writing a global mute.
            # A global "don't ask again" would leave every entry claiming
            # NW.js while silently running under Proton — the row would
            # describe something that isn't happening. Clearing the flag
            # makes the entry honest, and the Compatibility tab reappears
            # with it because that tab is bound to the same flag.
            #
            # Per-game by consequence: with several NW.js games you answer
            # once each, and re-tick by hand if the runtime comes back.
            # That is the cost of not having a global mute, and it is the
            # right way round.
            if _nw_dlg.checkbox_checked():
                _con = None
                try:
                    _con = db_con()
                    _con.execute("UPDATE games SET use_nwjs=0 WHERE id=?", (game["id"],))
                    _con.commit()
                except Exception as _e:
                    notes.append(f"[warn] couldn't clear use_nwjs: {_e}")
                finally:
                    if _con is not None:
                        _con.close()
                game["use_nwjs"] = 0
                notes.append("NW.js          disabled for this game at user request")
            if _nw_dlg.result_label() == "Open Settings":
                _NAGOLog.session(f"NW.js runtime unavailable for '{gname}' \u2014 launch "
                                 f"cancelled, user opened Settings")
                self.settings_requested.emit("tools")
                return None

        try:
            game_runner(game, self.config, nwjs, preflight=True)
        except LaunchAbort as exc:
            _NAGOLog.session(f"[warn] launch cancelled — '{gname}': {exc.title}")
            NAGOMessageBox.warning(None, exc.title, exc.text)
            return None
        return notes

    def _launch_diagnostics(self, plan, started: threading.Event):
        """Keep both filesystem walks off the UI and out of runner startup."""
        from ..case_clash import find_clashes, game_root
        token = _NAGOLog.launch_generation
        name = plan.game.get("name", "Game")
        exe = (plan.game.get("exe_path") or "").strip()
        pfx = plan.env.get("WINEPREFIX", "")

        def run():
            # Wrappers can rename the game or hand it off to another process.
            # Still run diagnostics when we cannot identify the executable.
            started.wait(12)
            if token != _NAGOLog.launch_generation:
                return
            warnings = []
            if pfx:
                try:
                    warnings.extend(locked_folder_warnings(pfx, str(Path(exe).parent) if exe else ""))
                except Exception as e:
                    warnings.append(f"[warn] locked-folder check failed: {e}")
            root = None
            try:
                root = game_root(exe)
                res = find_clashes(root) if root else None
            except Exception as e:
                res = {"error": str(e)}
            try:
                self._clash_result.emit(token, name, (warnings, root, res))
            except RuntimeError:
                pass  # page gone (app quitting)
        threading.Thread(target=run, name="nago-launch-diagnostics", daemon=True).start()

    def _clash_store(self, token: int, name: str, payload):
        if token != _NAGOLog.launch_generation:
            return
        from ..case_clash import log_lines, status_line
        warnings, root, res = payload
        for line in warnings:
            _NAGOLog.launch(line)
        if res is None:
            self.launch_notes_changed.emit()
            return
        if "error" in res:
            _NAGOLog.launch(f"name check     failed: {res['error']}")
            self.launch_notes_changed.emit()
            return
        n = len(res["pairs"])
        _NAGOLog.launch(f"name check     {res['entries']:,} names in {res['secs']:.2f} s"
                        f" — {n or 'no'} duplicate{'' if n == 1 else 's'}"
                        f"{' (partial)' if res['partial'] else ''}")
        if n:
            _NAGOLog.set_dupes(n, log_lines(root, res))
            self.status_warning.emit(status_line(name, res))
        self.launch_notes_changed.emit()

    def _launch_game_phase2(self, prep: dict):
        """Phase 2 of 2, on the main thread: build the command and env
        (launch_build.py), start the game and register it. Whatever way this
        is left before the game is running, _abort_launch undoes what prep
        and the build set up (HDR, comet, tool DPI)."""
        from ..launch import _log_launch
        game = prep.get("game") or {}
        gid = game.get("id")
        # Popped FIRST: _on_prep_finished reads a still-mapped worker as
        # "phase 2 never ran" and would undo this launch's HDR claim.
        # A cancelled worker can still report results after a retry.
        worker = self._launch_prep_workers.get(gid)
        if worker is None or worker is not self.sender():
            self._discard_cancelled_prep(prep)
            return
        self._launch_prep_workers.pop(gid, None)
        phase2 = time.monotonic()
        clicked = self._launch_clicked.get(gid, phase2)
        plan = None
        log_path = None
        spawned = False
        try:
            for _w in prep.get("warnings", []):
                self.status_warning.emit(_w)
            # Fold this launch's restore command into the claim made at the
            # Play click. Merged, not assigned: another HDR game that exited
            # during prep may have handed its restore to this claim.
            if prep["hdr_will_fire"]:
                self._hdr_games[gid] = _join_shell(self._hdr_games.get(gid, ""),
                                                   prep["hdr_post_cmd"])
            # comet was started by prep. Tracked now so an abort stops it.
            if prep.get("comet_proc") is not None:
                self._comet_procs[gid] = prep["comet_proc"]

            try:
                plan = new_plan(self, game, prep)
                fill_plan(self, plan)
            except LaunchAbort as a:
                self.status_message.emit(f"Launch cancelled: {a.title}")
                NAGOMessageBox.warning(None, a.title, a.text)
                return
            for _m in plan.status:
                self.status_message.emit(_m)

            built = time.monotonic()
            log_path = self._game_log_path(game)
            _env_diff = {k: v for k, v in plan.env.items() if os.environ.get(k) != v}
            _log_launch(game, plan.cmd, _env_diff, plan.pfx,
                        plan.umu_bin,
                        plan.env.get("PROTONDB_FIX", "") or plan.env.get("UMU_PROTONFIX", ""),
                        plan.runner.selection,
                        gamescope_active=plan.gamescope_active,
                        gamescope_hdr_ok=prep["gamescope_hdr_ok"],
                        gamescope_res=plan.gs_res,
                        hdr_tool=prep["hdr_tool_used"],
                        hdr_capable=prep["hdr_capable"],
                        hdr_switched=prep.get("hdr_switched"),
                        hdr_already_on=prep.get("hdr_already_on"),
                        share_paths=plan.env.get("STEAM_COMPAT_LIBRARY_PATHS", ""),
                        prep_secs=built - clicked)
            self._report_comet(prep)

            proc = self._spawn_game(plan, log_path)
            spawn_time = time.monotonic()
            self._register_launch(plan, proc)
            spawned = True
            # From here the game is running: a failure is logged, never shown
            # as a launch error. The upscaler starts only now — a window
            # search for a game that never started would run 90 s for nothing.
            try:
                self._ensure_poll_running()
            except RuntimeError as exc:
                _NAGOLog.session(f"[warn] game {gid} exit timer failed, retrying: {exc}")
                QTimer.singleShot(1000, self._ensure_poll_running)
            if prep.get("warnings"):
                self.status_warning.emit(f"Launched {game['name']} — {prep['warnings'][-1]}")
            else:
                self.status_message.emit(f"Launched: {game['name']}  (log: {log_path.name})")
            timings = {"preflight + prep": phase2 - clicked, "plan": built - phase2,
                       "logging + spawn": spawn_time - built}
            detail = " · ".join(f"{k} {v * 1000:.1f} ms" for k, v in timings.items())
            _NAGOLog.launch(f"NAGO spawn     {(spawn_time - clicked) * 1000:.1f} ms ({detail})")
            if prep.get("timings"):
                _NAGOLog.launch("Prep breakdown " + " · ".join(
                    f"{k} {v * 1000:.1f} ms" for k, v in prep["timings"].items()))
            for _step in (lambda: self._observe_startup(plan, proc, clicked, spawn_time),
                          lambda: self._start_upscaler(plan),
                          self._notify_running,
                          # Hides the window and switches the Game Log: not
                          # for a launcher that opened by itself.
                          lambda: (None if gid in self._auto_opened
                                   else self.game_launched.emit(str(log_path))),
                          lambda: self._set_last_played(gid)):
                try:
                    _step()
                except Exception as _e:
                    _NAGOLog.launch(f"[warn] after start: {_e}")
        except Exception as e:
            if spawned:
                _NAGOLog.session(f"[warn] game {gid} started but monitoring failed: {e}")
                self.status_warning.emit("Game started. Check the session log for monitoring errors.")
            else:
                self._report_launch_error(game, e, log_path)
        finally:
            # Every exit path: the game is now either tracked or not launching.
            self._launching_games.discard(gid)
            self._launch_clicked.pop(gid, None)
            if not spawned or plan.gtype == "steam":
                self.state_changed.emit(gid, False, False)
            if not spawned:
                self._abort_launch(gid, plan)

    def _spawn_game(self, plan, log_path: Path):
        """Start the game, its output going to the per-game log (last 3 kept),
        headed by the command, folder and every env var that differs from
        the system's.

        start_new_session: its own process group, so Force Terminate can
        killpg the whole tree without taking NAGO with it.

        stdin=DEVNULL — keep it. Started from a terminal, NAGO's stdin is a
        live pty, and a launcher script ending in `read` (Severed Chains:
        "Press enter to exit") would wait on it forever with the game long
        gone, leaving the card on Running. EOF makes `read` fail and the
        script end; under `set -e` that's exit code 1 on a clean close,
        which is expected. Don't feed it a newline instead: a `read` that
        succeeds can send a script down a branch it would have skipped."""
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log(log_path, keep=3)
        with open(log_path, "w") as log_file:
            log_file.write(f"=== NAGO launch: {plan.game['name']} ===\n")
            log_file.write(f"CMD : {log_command(plan.cmd)}\n")
            log_file.write(f"CWD : {plan.cwd}\n")
            log_file.write("ENV (overrides / additions vs system environment):\n")
            for k, v in sorted(plan.env.items()):
                if os.environ.get(k) != v:
                    log_file.write(f"  {log_env(k, v)}\n")
            log_file.write("=" * 40 + "\n\n")
            log_file.flush()
            # The child gets its own copy of the handle; ours closes here.
            return subprocess.Popen(plan.cmd, env=plan.env, cwd=plan.cwd,
                                    stdin=subprocess.DEVNULL,
                                    stdout=log_file, stderr=subprocess.STDOUT,
                                    start_new_session=True)

    def _register_launch(self, plan, proc) -> None:
        """Track a started game for the exit poll and the UI.

        Steam: the Popen is only the steam:// hand-off, so the game is watched
        by appid (/proc scan) and its card turns Running once it's seen. HDR
        restores stay in self._hdr_games so exits can defer the SDR restore
        while another HDR game still runs."""
        game, gid = plan.game, plan.game["id"]
        post_cmd = (game.get("post_exit_cmd") or "").strip()
        now = time.monotonic()
        snapshot = self._entries[gid] = dict(game)
        if plan.gtype != "steam" and plan.pfx:
            # Shared-prefix checks need the resolved build even when the saved
            # pin was deleted or the global default changes mid-session.
            snapshot["prefix_path"] = str(plan.pfx)
            snapshot["proton_path"] = plan.runner.selection or plan.runner.proton_arg
        if plan.gtype == "steam":
            appid = (game.get("exe_path") or "").strip()
            self._steam_watched[appid] = (gid, post_cmd, now)
            self._session_starts[gid] = now
            return
        self._running_games[gid] = (proc, post_cmd, bool(game.get("auto_backup")))
        # Leftover Windows services (Proton/GOG prefixes only). Opt out with
        # NAGO_KEEP_SERVICES=1 in the entry's or the global env.
        if (plan.gtype in ("proton", "gog") and plan.pfx
                and str(plan.env.get("NAGO_KEEP_SERVICES", "")).strip().lower()
                not in ("1", "true", "yes", "on")):
            self._svc_watch[gid] = {"pfx": plan.pfx, "name": game.get("name", ""),
                                    "armed": False, "idle_since": None, "termed": None}
        if plan.tool_dpi_wrapped:
            self._tool_dpi_restore[gid] = (plan.reg_bin, plan.env, plan.win_exe_path,
                                           plan.pfx, plan.dpi_gen)
        self._session_starts[gid] = now
        try:
            self.state_changed.emit(gid, True, False)
            self._dx_arm(game, proc.pid)
        except Exception as e:
            _NAGOLog.session(f"[warn] game {gid} started but card or graphics scan failed: {e}")

    def _abort_launch(self, gid: int, plan) -> None:
        """Undo a launch that ended before its game was running: the display
        back to SDR (unless another HDR game needs it), comet stopped (urgent:
        no game ever connected, so its own --quit never fires), and the tool
        DPI put back if it was already written. OptiScaler cleans itself up
        once the prefix is idle."""
        try:
            _restore = self._release_hdr(gid, "launch aborted")
            if _restore:
                self._run_hdr_restore(_restore, "launch aborted — back to SDR")
        except Exception as _e:
            _NAGOLog.launch(f"[error] HDR restore after abort failed: {_e}")
        try:
            self._stop_comet(gid, urgent=True)
        except Exception as exc:
            _NAGOLog.session(f"[warn] game {gid} Comet cleanup failed: {exc}")
        if plan is not None and plan.tool_dpi_wrapped and plan.dpi_gen is not None:
            try:
                threading.Thread(target=_restore_tool_dpi,
                                 args=(plan.reg_bin, plan.env, plan.win_exe_path,
                                       plan.pfx, plan.dpi_gen),
                                 daemon=True).start()
                _NAGOLog.launch("tool DPI       launch aborted — putting it back")
            except (RuntimeError, OSError) as exc:
                _NAGOLog.session(f"[warn] game {gid} could not start DPI restore after abort: {exc}")

    @staticmethod
    def _set_last_played(gid: int) -> None:
        con = None
        try:
            con = db_con()
            con.execute("UPDATE games SET last_played = datetime('now') WHERE id = ?", (gid,))
            con.commit()
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    def _report_comet(self, prep: dict) -> None:
        """comet (GOG Galaxy service, per-game opt-in) was started by prep so
        it's listening before the Galaxy SDK probes it. Fail-soft: a problem
        is reported and the game still starts. Success is reported too, or a
        working comet and an ignored checkbox would look the same."""
        if not prep.get("comet_ran"):
            return
        proc, warn = prep.get("comet_proc"), prep.get("comet_warn", "")
        if warn:
            self.status_message.emit(warn)
            _NAGOLog.launch(f"  comet          {warn}")
        elif proc is not None:
            self.status_message.emit("comet started — GOG online features active")
            _NAGOLog.launch(f"  comet          started (pid {proc.pid}, tracked)")
        else:
            # A hand-run comet or an orphan from a NAGO crash: reused, but an
            # orphan's token may be hours stale and fail silently.
            self.status_message.emit(f"comet already running on port {COMET_PORT} — reusing it")
            _NAGOLog.launch(f"  comet          port {COMET_PORT} already held — reusing an "
                            f"untracked instance (may be stale)")

    def _start_upscaler(self, plan) -> None:
        """AI upscaler: `upscale -t <window title> -m <model>` beside the game.
        _UpscalerLaunchWorker finds the window by process, then by title words
        (exe names often don't match the title), and returns its exact title."""
        from ..launch import _UpscalerLaunchWorker
        game = plan.game
        if not game.get("upscale_enabled") or plan.gtype == "steam":
            return
        _NAGOLog.launch("-" * 64)
        _NAGOLog.launch("UPSCALER")
        _NAGOLog.launch("  enabled        yes")
        _NAGOLog.launch(f"  binary         {plan.upscale_bin or '(not found)'}")
        if not plan.upscale_bin:
            _NAGOLog.launch("  status         SKIPPED — 'upscale' not found on PATH")
            _NAGOLog.launch("                 install: pip install linux-rt-upscaler")
            return
        if plan.gtype in ("proton", "gog"):
            _NAGOLog.launch("  wayland        PROTON_ENABLE_WAYLAND=0 injected (XWayland forced)")
        else:
            _NAGOLog.launch(f"  wayland        {plan.native_x11_note}")
        model = game.get("upscale_model", "fast") or "fast"
        _NAGOLog.launch(f"  model          {model}")
        sides = ("top", "bottom", "left", "right")
        crop = _parse_upscale_crop(game.get("upscale_crop", ""))
        crop_args = [f"--crop-{s}={px}" for s, px in zip(sides, crop) if px]
        if crop_args:
            _NAGOLog.launch("  crop           "
                            + "  ".join(f"{s}={px}" for s, px in zip(sides, crop) if px))
        _NAGOLog.launch("  status         looking for the game window (every 0.5s, up to 90s)")
        env = plan.upscale_env
        gname = game["name"]
        launched = self._running_games.get(game["id"])

        def _on_ready(_bin: str, _title: str, _model: str, _gid: int, _log_msg: str):
            if _log_msg:
                _NAGOLog.launch(_log_msg)
            self._upscaler_worker = None
            if not _title:
                return
            # The game may have ended since the window was found; its exit
            # cleanup has run, so an upscaler started now would never stop.
            if launched is None or self._running_games.get(_gid) is not launched:
                _NAGOLog.launch("  status         game already exited — upscaler not started")
                return
            cmd = [_bin, "-t", _title, "-m", _model, *crop_args, "--quiet"]
            _NAGOLog.launch(f"  command        {shlex.join(cmd)}")
            try:
                up = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT,
                                      preexec_fn=_set_pdeathsig_sigterm)
                self._upscale_procs[_gid] = up
                _NAGOLog.launch(f"  upscaler pid   {up.pid}")
                threading.Thread(target=_upscaler_log_pump, args=(up, gname),
                                 daemon=True).start()
            except Exception as _e:
                _NAGOLog.launch(f"  upscaler error {_e}")

        worker = _UpscalerLaunchWorker(
            plan.upscale_bin, model, game, self._running_games,
            prefix=plan.pfx if plan.gtype in ("proton", "gog") else "", parent=self)
        worker.session = self._windows.get(game["id"])
        worker.ready.connect(_on_ready)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._upscaler_worker = worker

    def _report_launch_error(self, game: dict, e: Exception, log_path) -> None:
        import traceback as _tb
        tb = _tb.format_exc()
        name = game.get("name", "?") if isinstance(game, dict) else "?"
        _NAGOLog.launch("=" * 64)
        _NAGOLog.launch(f"LAUNCH ERROR  game={name!r}")
        _NAGOLog.launch(f"  {e}")
        _NAGOLog.launch(tb.strip())
        _NAGOLog.launch("=" * 64)
        if log_path is not None and Path(log_path).exists():
            try:
                with open(log_path, "a") as f:
                    f.write("\n[NAGO] Launch error: " + str(e) + "\n" + tb)
            except OSError as exc:
                _NAGOLog.session(f"[warn] Could not append launch error to log: {exc}")
        exe = (game.get("exe_path") or "") if isinstance(game, dict) else ""
        failed_path = getattr(e, "filename", None)
        if failed_path and str(failed_path) != exe and isinstance(e, (FileNotFoundError, PermissionError)):
            msg = f"{e.strerror or 'Cannot access launch path'}: {failed_path}"
        elif isinstance(e, FileNotFoundError):
            noun = UTIL_NOUN if (isinstance(game, dict) and game.get("is_tool")) else "Game"
            msg = (f"{noun} executable not found:\n{exe}\n\nCheck the path in Edit." if exe
                   else f"{noun} executable not found. Check the path in Edit.")
        elif isinstance(e, PermissionError):
            msg = (f"Permission denied — could not make executable runnable:\n{exe}"
                   "\n\nTry: chmod +x \"<path>\" in a terminal." if exe else
                   "Permission denied launching the game executable.\n\nSee Game Log for details.")
        else:
            msg = str(e) + "\n\nSee Game Log for details."
        self.status_message.emit(f"Launch failed: {name}")
        NAGOMessageBox.critical(None, "Launch Error", msg)

    # ── Launch time log ──────────────────────────────────────────────────────
    def _observe_startup(self, plan, proc, clicked: float, spawned: float) -> None:
        """Observe milestones, without making the game wait for monitoring.

        These are first sightings relative to Play. A short-lived stage may
        escape sampling, so don't assign its duration to the next stage.
        """
        started = threading.Event()
        if plan.gtype in ("proton", "gog"):
            if plan.pfx:
                self._observe_timeline(plan, proc, clicked, spawned)
            self._launch_diagnostics(plan, started)
        if not (plan.umu_bin or plan.wine_native):
            return
        token = _NAGOLog.launch_generation
        exe = Path(plan.game.get("exe_path") or "").name
        name = plan.game.get("name") or exe
        # Linux comm is truncated at 15 bytes, including for non-ASCII names.
        target = os.fsencode(exe)[:15].lower()
        checks = plan.umu_checks
        runner = "umu" if plan.umu_bin else "System Wine"

        def run():
            seen = {}
            pending = checks
            try:
                while time.monotonic() - spawned < 180:
                    rc = proc.poll()
                    if rc is None:
                        for pid in _proc_tree_pids(proc.pid):
                            try:
                                with open(f"/proc/{pid}/comm", "rb") as f:
                                    comm = f.read().rstrip(b"\n").lower()
                            except OSError:
                                continue
                            now = time.monotonic()
                            if comm == target and (pid != proc.pid or runner == "System Wine"):
                                seen.setdefault("executable", now)
                            elif comm in (b"pv-adverb", b"srt-bwrap", b"bwrap"):
                                seen.setdefault("container", now)
                            elif comm.startswith(b"wine"):
                                seen.setdefault("Wine", now)
                    # Only record daily attempts once umu got as far as
                    # runtime startup, or exited cleanly between samples.
                    # Neither a failed Popen nor a wrapper failure counts.
                    if pending and (seen or rc == 0):
                        self._umu_started.emit(pending)
                        pending = []
                    if rc is not None or "executable" in seen:
                        break
                    # Back off full /proc walks for long downloads and handoffs.
                    time.sleep(0.25 if time.monotonic() - spawned < 10 else 1.0)
                parts = [f"after Play: runner +{spawned - clicked:.3f}s"]
                parts.extend(f"{label} +{t - clicked:.2f}s" for label, t in seen.items())
                outcome = (f"first sighting of {exe}"
                           if "executable" in seen else "initial executable not seen in runner tree")
                msg = f"[launch time] {name}: {outcome} ({runner} · {' · '.join(parts)})"
                self._timing_result.emit(token, msg)
            except RuntimeError:
                pass  # page gone
            finally:
                started.set()

        threading.Thread(target=run, name="nago-launch-time", daemon=True).start()

    def _store_timing(self, token: int, msg: str):
        _NAGOLog.session(msg)
        if token == _NAGOLog.launch_generation:
            _NAGOLog.launch(msg)
            self.launch_notes_changed.emit()

    def _game_log_path(self, game: dict) -> Path:
        """Compute the per-game log file path."""
        return NAGO_HOME / "logs" / f"{slugify(game['name'])}_{game['id']}.log"

    def _rotate_log(self, log_path: Path, keep: int = 3):
        """Rotate logs: log → log.1 → log.2 → … → log.<keep-1>; oldest is dropped."""
        if not log_path.exists():
            return
        try:
            # Drop the oldest by going from highest down: e.g. log.2 → log.3 (gone), log.1 → log.2, log → log.1
            for i in range(keep - 1, 0, -1):
                older = log_path.with_suffix(log_path.suffix + f".{i}")
                newer = log_path.with_suffix(log_path.suffix + f".{i+1}")
                if older.exists():
                    if i + 1 >= keep:
                        older.unlink(missing_ok=True)
                    else:
                        older.rename(newer)
            log_path.rename(log_path.with_suffix(log_path.suffix + ".1"))
        except Exception as e:
            print(f"[log] rotation failed for {log_path}: {e}")
