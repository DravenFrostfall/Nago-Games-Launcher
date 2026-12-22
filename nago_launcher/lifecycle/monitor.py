"""Process and Steam polling, playtime checkpoints and exit cleanup."""

from contextlib import closing
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QTimer

from ..config import get_setting
from ..common import NAGO_HOME
from ..logs import _NAGOLog
from ..db import db_con
from ..gog import _comet_reap, SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL
from ..prefix import _norm_prefix_path, slugify
from ..display import invalidate_display_probe
from ..tools import SteamPlaytimeWorker
from ..processes import _any_pid_alive, _steam_app_busy, _steam_running_pid_map
from ..wine_reg import (
    _prefix_service_images, _restore_tool_dpi, _SVC_GRACE_S, _SVC_HANDOFF_GRACE_S, _SVC_KILL_AFTER_S,
    _wine_procs_by_prefix,
)
from ..run_in_prefix import _fire_steam_exit_post_cmd_async


def hand_over_hdr(controllers) -> None:
    """NAGO is quitting while an HDR game runs. Nobody would be left to put
    the display back, so a small shell process outlives NAGO: it waits for
    those games to close, then runs their restore commands. A game that isn't
    up yet has no process to wait for, so its restore runs right away.

    /proc and not `kill -0`: same answer, no permission to worry about."""
    from ..display import _HDR_HOLDERS, _join_shell
    cmd = _join_shell(*_HDR_HOLDERS.values())
    pids = {pid for gid in _HDR_HOLDERS for c in controllers for pid in c._session_pids(gid)}
    _HDR_HOLDERS.clear()
    if not cmd:
        return
    wait = 'for p in "$@"; do while [ -e "/proc/$p" ]; do sleep 2; done; done\n'
    subprocess.Popen(["/bin/sh", "-c", wait + cmd, "nago-hdr-restore", *map(str, sorted(pids))],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


class SessionMonitor:
    def running_ids(self) -> set:
        """Entries actually up: Popen-tracked ones, plus Steam games once the
        /proc scan has seen them (not while Steam is still starting them)."""
        ids = set(self._running_games)
        ids.update(e[0] for a, e in self._steam_watched.items() if a in self._steam_seen)
        return ids

    def _notify_running(self):
        """Emit running_changed only when the set really changed — called
        after each exit-poll tick, at launch and when an entry is dropped,
        so no timer of its own."""
        sig = frozenset(self.running_ids())
        if sig != self._running_sig:
            self._running_sig = sig
            self.running_changed.emit()

    def _ensure_poll_running(self):
        """Start the exit-poll timer if it isn't already running.
        Called whenever a game is added to _running_games or _steam_watched."""
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def _session_pids(self, gid: int) -> set:
        """Processes that show this entry is still up: its runner, the game
        processes confirmed in its prefix, or what Steam started."""
        pids = set()
        if gid in self._running_games:
            pids.add(self._running_games[gid][0].pid)
        session = self._windows.get(gid)
        if session:
            pids.update(target[0] for target in session.targets)
        for appid, entry in self._steam_watched.items():
            if entry[0] == gid:
                pids.update(self._steam_pids.get(appid, ()))
        return pids

    def _stop_comet(self, gid: int, urgent: bool = False):
        """Wind down the comet spawned for this game, if any. Returns the
        thread doing it, for a caller that must wait (quitting NAGO).

        Does NOT kill on the spot. comet's achievement/statistic upload
        (sync_routine) runs after the game's socket closes, so signalling it
        the instant the game process exits loses everything unlocked since its
        last 10s sync tick. _comet_reap waits for the clean --quit exit first
        and only escalates if that never comes.

        urgent=True shortens every window for the app-quit path, where waiting
        45 seconds is not an option. Still SIGINT-first, so a short sync can
        still complete. The window is already gone by then (app._run_app).

        Safe to call for games that never had a comet.
        """
        proc = self._comet_procs.pop(gid, None)
        if proc is None:
            return None
        try:
            if proc.poll() is not None:
                return None   # already exited on its own — synced cleanly
            if urgent:
                kwargs = dict(quit_grace=0.5, sigint_grace=6.0, sigterm_grace=1.0)
            else:
                kwargs = {}
            _NAGOLog.session(
                f"[comet] game {gid} exited — waiting for comet (pid {proc.pid}) "
                f"to finish syncing and quit")
            reaper = threading.Thread(target=_comet_reap, args=(proc,), kwargs=kwargs,
                                      daemon=True)
            reaper.start()
            return reaper
        except Exception as e:
            _NAGOLog.session(f"[warn] [comet] shutdown failed for game {gid}: {e}")
            return None

    def _watch_leftover_services(self):
        """End Windows services an app leaves running after it quits.

        Per running Proton/GOG entry, each poll tick: the prefix's Windows
        processes (Wine's own C:\\windows ones excluded) are split into
        registered services (system.reg ImagePath) and everything else.
        Once the entry has had a non-service process (armed), and only
        services have been left for _SVC_GRACE_S, they get SIGTERM, then
        SIGKILL after _SVC_KILL_AFTER_S. The wineserver then exits on its own
        and umu returns, so the normal exit path runs seconds after the app
        closes instead of minutes. Anything else running in the prefix — the
        app, a launcher's game, another entry sharing the prefix — counts as
        'everything else' and disarms it."""
        if not self._svc_watch:
            return
        for _g in [g for g in self._svc_watch if g not in self._running_games]:
            self._svc_watch.pop(_g, None)
        if not self._svc_watch:
            return
        # While the app's own processes (the non-service ones from the last
        # pass) are alive there's nothing to do: a stat per pid instead of
        # reading every process's environ every 2 s for the whole session.
        # Services may be signing in or belong to an existing client.
        due = {}
        for gid, watch in self._svc_watch.items():
            session = self._windows.get(gid)
            if session and session.protect_services():
                watch["idle_since"] = watch["termed"] = None
                continue
            if session and session.started is not None:
                watch["armed"] = True
            if not (watch.get("live") and _any_pid_alive(watch["live"])):
                due[gid] = watch
        if not due:
            return
        procs = _wine_procs_by_prefix({w["pfx"] for w in due.values()})
        now = time.monotonic()
        for gid, w in list(due.items()):
            plist = procs.get(_norm_prefix_path(w["pfx"]), [])
            if not plist:
                w["idle_since"], w["live"] = None, ()
                continue
            images = _prefix_service_images(w["pfx"])
            svcs = [(pid, p) for pid, p in plist if p in images]
            if len(svcs) != len(plist):
                w["armed"], w["idle_since"], w["termed"] = True, None, None
                w["live"] = tuple(pid for pid, p in plist if p not in images)
                continue
            w["live"] = ()
            if not w["armed"]:
                continue
            if w["idle_since"] is None:
                w["idle_since"] = now
                continue
            names = ", ".join(sorted({p.rsplit("\\", 1)[-1] for _, p in svcs}))
            if w["termed"] is None:
                session = self._windows.get(gid)
                # A store stub may still be handing off to its client. Wait
                # longer, but never forever: a cancelled sign-in leaves only
                # services, which keep the runner (and the card) alive.
                grace = (_SVC_HANDOFF_GRACE_S if session and session.awaiting_client()
                         else _SVC_GRACE_S)
                if now - w["idle_since"] < grace:
                    continue
                sig, w["termed"] = signal.SIGTERM, now
                _NAGOLog.launch(f"leftover svc   {w['name']}: app closed, only services "
                                f"left ({names}) — ending them (NAGO_KEEP_SERVICES=1 "
                                f"to keep)")
            elif now - w["termed"] >= _SVC_KILL_AFTER_S:
                sig, w["termed"] = signal.SIGKILL, float("inf")
                _NAGOLog.launch(f"leftover svc   {w['name']}: still running after "
                                f"SIGTERM — SIGKILL ({names})")
            else:
                continue
            for pid, _p in svcs:
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass

    # Seconds between playtime checkpoints while a game runs.
    _PT_CHECKPOINT_S = 300

    def _session_seconds(self, gid: int, start: float) -> float:
        """Time in the game itself. Falls back to the time since Play when
        NAGO can't see the game's programs (native games, Utilities)."""
        now = time.monotonic()
        session = self._windows.get(gid)
        played = session.play_seconds(now) if session else None
        return max(0.0, now - start) if played is None else played

    def _flush_playtime(self, gid: int, final: bool = False) -> int:
        """Write the running session's playtime to the DB; return its minutes.

        The one place session time is recorded — native, Proton and Steam
        exits, the periodic checkpoint and the quit path all come through here.

        final=False (checkpoint): credit the whole minutes played so far and
        keep the session open. Playtime used to be written only when the game
        exited, so a NAGO crash, a logout or a power cut lost the entire
        session however long it was.

        final=True (exit / quit): close the session. Rounds to the NEAREST
        minute — flooring dropped up to 59 s from every session, and every
        session under a minute entirely.

        Only the minutes not yet credited are added, with a SQL increment, so
        a checkpoint is never counted twice and a playtime edited by hand
        mid-session isn't overwritten by a stale read. time.monotonic() does
        not advance during suspend, so a PC put to sleep with the game open
        isn't counted.
        """
        start = self._session_starts.get(gid)
        if start is None:
            self._session_credited.pop(gid, None)
            return 0
        secs = self._session_seconds(gid, start)
        mins = int((secs + 30) // 60) if final else int(secs // 60)
        credited = self._session_credited.get(gid, 0)
        if final:
            self._session_starts.pop(gid, None)
            self._session_credited.pop(gid, None)
        delta = mins - credited
        if delta <= 0:
            return mins
        con = None
        try:
            con = db_con()
            con.execute(
                "UPDATE games SET playtime_minutes=COALESCE(playtime_minutes,0)+?, "
                "last_session_minutes=? WHERE id=?",
                (delta, mins, gid)
            )
            con.commit()
            if final:
                row = con.execute(
                    "SELECT playtime_minutes FROM games WHERE id=?", (gid,)
                ).fetchone()
                if row:
                    self.playtime_changed.emit(gid, int(row[0] or 0))
            else:
                self._session_credited[gid] = mins
        except Exception as e:
            _NAGOLog.session(f"[warn] playtime update failed for game {gid}: {e}")
            if final:
                # The session is over, so no later checkpoint picks this up.
                self._unsaved_playtime.append((gid, delta, mins))
                QTimer.singleShot(15000, self._save_unsaved_playtime)
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return mins

    def _save_unsaved_playtime(self) -> None:
        """Retry sessions whose last write failed (a locked database, say)."""
        while self._unsaved_playtime:
            gid, delta, mins = self._unsaved_playtime[0]
            try:
                with closing(db_con()) as con, con:
                    con.execute("UPDATE games SET playtime_minutes=COALESCE(playtime_minutes,0)+?, "
                                "last_session_minutes=? WHERE id=?", (delta, mins, gid))
                    row = con.execute("SELECT playtime_minutes FROM games WHERE id=?",
                                      (gid,)).fetchone()
            except Exception as e:
                _NAGOLog.session(f"[warn] playtime retry failed for game {gid}: {e}")
                QTimer.singleShot(60000, self._save_unsaved_playtime)
                return
            self._unsaved_playtime.pop(0)
            _NAGOLog.session(f"[playtime] saved {delta} min for game {gid} on a retry")
            if row:
                self.playtime_changed.emit(gid, int(row[0] or 0))

    def _steam_gids_not_up(self) -> set:
        """Steam entries launched but not yet seen running — their clock
        hasn't started (see the first-seen reset in _poll_running_games)."""
        return {e[0] for a, e in self._steam_watched.items()
                if a not in self._steam_seen}

    def flush_all_playtime(self, final: bool = False) -> None:
        """Checkpoint (or, on quit, close) every running session."""
        skip = self._steam_gids_not_up()
        for gid in list(self._session_starts):
            if gid not in skip:
                self._flush_playtime(gid, final=final)
        if final:
            # Quitting NAGO: keep what the DirectX checks saw so far.
            for gid in list(self._dx_watch):
                self._dx_finish(gid)

    def _poll_running_games(self):
        """Detect games that have exited and clean up trackers + UI.
        Runs the per-game post-exit command if one is configured.

        Two tracking paths:
          • _running_games  — runner exit via Popen.poll(), with a live game guard
          • _steam_watched  — Steam games tracked via SteamAppId in /proc
        """
        try:
            self._watch_leftover_services()
        except Exception as e:
            _NAGOLog.session(f"[warn] leftover-service watch failed: {e}")

        # ── Playtime checkpoint ───────────────────────────────────────────
        if time.monotonic() - self._pt_checkpoint_at >= self._PT_CHECKPOINT_S:
            self._pt_checkpoint_at = time.monotonic()
            self.flush_all_playtime()
        if self._dx_watch:
            self._dx_tick()

        # ── Native / Proton: Popen-based tracking ─────────────────────────
        if self._running_games:
            exited = []
            for gid, (proc, post_cmd, do_auto_bk) in self._running_games.items():
                try:
                    code = proc.poll()
                except Exception as exc:
                    # An unknown state is not a confirmed exit. Never start a
                    # backup or restore the display under a possibly live game.
                    if gid not in self._poll_errors:
                        self._poll_errors.add(gid)
                        _NAGOLog.session(f"[warn] game {gid} poll failed, retrying: {exc}")
                        self.status_warning.emit("Could not check game status. Retrying…")
                    continue
                self._poll_errors.discard(gid)
                # RDR2 can disappear during Rockstar sign-in even after Vulkan
                # loads. Only runner exit can start cleanup. A verified game
                # still alive after its wrapper exits can only delay it.
                if code is None:
                    continue
                session = self._windows.get(gid)
                if session and session.alive():
                    continue
                exited.append((gid, post_cmd, do_auto_bk, code))
            for gid, post_cmd, do_auto_bk, _exit_code in exited:
                self._running_games.pop(gid, None)
                self._svc_watch.pop(gid, None)
                self._finish_game(gid, post_cmd, do_auto_bk, _exit_code)
                self._stop_windows_watch(gid)

        if self._steam_watched:
            self._poll_steam()
        if not self._running_games and not self._steam_watched:
            self._poll_timer.stop()

    def _poll_steam(self):
        STEAM_LAUNCH_GRACE = 90.0
        # The full /proc pass (every process's environ) runs only when needed:
        #  • a game seen running: just stat its known pids; full pass only
        #    once they're all gone, to confirm the exit;
        #  • a game not up yet: every tick for the launch grace, then every
        #    10 s while Steam updates it (up to 30 min).
        _now = time.monotonic()
        _scan = False
        for appid, entry in self._steam_watched.items():
            if appid in self._steam_seen:
                if not _any_pid_alive(self._steam_pids.get(appid, ())):
                    _scan = True
            else:
                _launched = entry[2] if len(entry) > 2 else _now
                if (_now - _launched <= STEAM_LAUNCH_GRACE + 2
                        or _now - self._steam_scan_at >= 10):
                    _scan = True
        if _scan:
            self._steam_scan_at = _now
            _pid_map = _steam_running_pid_map()
            for _a, _p in _pid_map.items():
                if _a in self._steam_watched:
                    self._steam_pids[_a] = _p
            running_appids = set(_pid_map)
        else:
            running_appids = set(self._steam_seen)

        for appid, entry in list(self._steam_watched.items()):
            gid         = entry[0]
            post_cmd    = entry[1]
            launched_at = entry[2] if len(entry) > 2 else time.monotonic()
            if not _scan and appid not in self._steam_seen:
                continue        # not up yet and no scan this tick
            currently_running = (appid in running_appids)

            if currently_running:
                if appid not in self._steam_seen:
                    # First sighting. The clock was started at the Play click,
                    # which counted Steam's own startup, updates and shader
                    # compiles (up to 30 min of waiting) as playtime.
                    self._session_starts[gid] = time.monotonic()
                    self._session_credited.pop(gid, None)
                    game = self._entries.get(gid)
                    if game is not None:
                        self._dx_arm(game, appid)
                    self._steam_seen.add(appid)
                    self.state_changed.emit(gid, True, False)
            elif appid in self._steam_seen:
                self._entries.pop(gid, None)
                self._steam_watched.pop(appid, None)
                self._steam_seen.discard(appid)
                # Same signal as a NAGO-started game's exit (the main
                # window's Show on game exit listens for it).
                self.game_exited.emit(gid)
                self._dx_finish(gid)
                # Released here, run with the post-exit cmd below. "" when
                # this entry has no HDR tick, switched nothing, or another
                # HDR game still needs the monitor.
                _steam_hdr_restore = self._release_hdr(gid)
                # ── Steam exit: apply LOCAL session time first ───────────
                # The Steam Web API is authoritative but (a) needs an API
                # key and (b) lags minutes behind exit, so on its own it
                # often records nothing. Add the locally-timed session like
                # native/proton games do; the API sync below will overwrite
                # with the true total when it can (it only updates if its
                # value is higher, so it can't shrink a fresh local bump).
                self._flush_playtime(gid, final=True)
                try:
                    self._sync_steam_playtime(gid, appid)
                except Exception as exc:
                    _NAGOLog.session(f"[warn] Steam playtime sync unavailable for game {gid}: {exc}")
                self.state_changed.emit(gid, False, False)
                # Always called — it logs even when there's nothing to fire.
                # Runs on its own thread, never blocking the poll loop.
                _fire_steam_exit_post_cmd_async(post_cmd, identifier=appid,
                                                hdr_restore_cmd=_steam_hdr_restore)
                if _steam_hdr_restore:
                    invalidate_display_probe()
            else:
                _waited = time.monotonic() - launched_at
                # Steam updating/validating the game before it starts can
                # take far longer than the grace. While its appmanifest
                # says so (StateFlags other than 4 = fully installed), keep
                # waiting, up to 30 minutes.
                if (STEAM_LAUNCH_GRACE < _waited <= 1800
                        and _steam_app_busy(appid)):
                    continue
                if _waited > STEAM_LAUNCH_GRACE:
                    self._steam_watched.pop(appid, None)
                    self._entries.pop(gid, None)
                    self._session_starts.pop(gid, None)
                    self._session_credited.pop(gid, None)
                    # The game never came up, so no exit will ever fire —
                    # restore SDR here or the monitor stays in HDR
                    # indefinitely. Same last-HDR-game guard as the normal
                    # exit path: pop self first, defer if another HDR game
                    # is still up.
                    _hdr_timeout_cmd = self._release_hdr(gid, "steam launch timeout")
                    if _hdr_timeout_cmd:
                        self._run_hdr_restore(_hdr_timeout_cmd,
                                              "steam launch timed out — back to SDR")
                    self.status_message.emit(
                        f"Steam game {appid} did not start within {int(STEAM_LAUNCH_GRACE)}s."
                    )

        for _a in [a for a in self._steam_pids if a not in self._steam_watched]:
            self._steam_pids.pop(_a, None)


    def _sync_steam_playtime(self, gid, appid):
        key = get_setting("steam_api_key", self.config)
        if not key:
            return

        def apply(bulk):
            fresh = bulk.get(appid, 0)
            if fresh <= 0:
                return
            try:
                # A delayed Steam total can never reduce the local session total.
                with closing(db_con()) as con, con:
                    changed = con.execute(
                        "UPDATE games SET playtime_minutes=? WHERE id=? AND COALESCE(playtime_minutes,0)<?",
                        (fresh, gid, fresh)).rowcount
                if changed:
                    self.playtime_changed.emit(gid, fresh)
            except Exception as exc:
                _NAGOLog.session(f"[warn] Steam playtime update failed for game {gid}: {exc}")

        worker = SteamPlaytimeWorker(key)
        worker.done.connect(apply)
        worker.finished.connect(lambda: self._steam_exit_workers.discard(worker))
        worker.finished.connect(worker.deleteLater)
        self._steam_exit_workers.add(worker)
        try:
            worker.start()
        except Exception:
            self._steam_exit_workers.discard(worker)
            worker.deleteLater()
            raise

    _EXIT_HINTS = {1: " (general error)", 127: " (command not found)",
                   134: " (abort/assert)", 137: " (killed — OOM or SIGKILL)",
                   139: " (segfault)", 143: " (SIGTERM)"}

    def _finish_game(self, gid: int, post_cmd: str, do_auto_bk: bool, exit_code) -> None:
        """The one place a NAGO-started game's session ends (normal exit,
        crash and Force Terminate all arrive here through the exit poll).

        Order: what draws over the game first, then the UI, the records, what
        the session held, and last what you asked to run after it — the
        auto-backup, then your post-exit command once the backup is done, so
        a command that syncs or moves saves never races the backup.

        Each step runs on its own: one failing (a locked DB, say) never skips
        the ones after it, so the display always goes back to SDR."""
        launched = self._entries.pop(gid, None)

        def step(what, fn):
            try:
                fn()
            except Exception as e:
                _NAGOLog.session(f"[warn] exit of game {gid}: {what} failed: {e}")

        def stop_upscaler():
            # It latches onto windows: stop it before anything else.
            up = self._upscale_procs.pop(gid, None)
            if up is not None:
                up.terminate()
                _NAGOLog.launch(f"Upscaler terminated  pid={up.pid}  game_id={gid}")

        def records():
            start = self._session_starts.get(gid)
            had_session = start is not None
            if had_session:
                in_game = self._session_seconds(gid, start)
                since_play = time.monotonic() - start
            mins = self._flush_playtime(gid, final=True)
            _NAGOLog.launch("-" * 64)
            _NAGOLog.launch(f"EXIT  game_id={gid}")
            hint = self._EXIT_HINTS.get(exit_code, " (non-zero)") if exit_code else ""
            _NAGOLog.launch(f"Exit code      {exit_code if exit_code is not None else '(unknown)'}{hint}")
            if had_session:
                _NAGOLog.launch(f"Session time   {mins} min  (game open {in_game:.0f} s, "
                                f"{since_play:.0f} s since Play)")
            threading.Thread(target=self._log_resolved_proton, args=(gid,),
                             name="nago-exit-proton", daemon=True).start()
            threading.Thread(target=self._report_crash_hint, args=(gid,),
                             name="nago-exit-crash-hint", daemon=True).start()

        def tool_dpi():
            # Waits for the prefix to go idle, so threaded.
            dpi = self._tool_dpi_restore.pop(gid, None)
            if dpi:
                threading.Thread(target=_restore_tool_dpi, args=dpi, daemon=True).start()
                _NAGOLog.launch(f"tool DPI       restore fired for game {gid}")

        def hdr():
            # Only when this was the last HDR game, and only what was switched.
            cmd = self._release_hdr(gid)
            if cmd:
                self._run_hdr_restore(cmd, "started (back to SDR)")

        def after():
            if do_auto_bk:
                self._auto_backup_game(
                    gid, launched=launched,
                    on_finished=(lambda c=post_cmd: self._run_post_exit(c)) if post_cmd else None)
            elif post_cmd:
                self._run_post_exit(post_cmd)

        step("upscaler", stop_upscaler)
        step("card", lambda: self.state_changed.emit(gid, False, False))
        step("exit signal", lambda: self.game_exited.emit(gid))
        if launched and launched.get("game_type") in ("proton", "gog") and launched.get("prefix_path"):
            step("prefix stats", lambda: self.prefix_exited.emit(launched["prefix_path"]))
        step("graphics API scan", lambda: self._dx_finish(gid))
        step("playtime", records)
        step("last played", lambda: self._set_last_played(gid))   # "N minutes ago" counts from the end
        step("comet", lambda: self._stop_comet(gid))   # gets time to sync achievements
        step("tool DPI", tool_dpi)
        step("HDR restore", hdr)
        step("backup / post-exit command", after)

    def _run_post_exit(self, post_cmd: str) -> None:
        try:
            subprocess.Popen(post_cmd, shell=True, stdin=subprocess.DEVNULL)  # output → Terminal tab
            _NAGOLog.launch("Post-exit cmd  started")
        except Exception as e:
            self.status_message.emit(f"Post-exit command failed: {e}")
            _NAGOLog.launch(f"[error] Post-exit command failed: {type(e).__name__}")

    def _report_crash_hint(self, gid: int) -> None:
        """Thread: a crash line with a known fix in the game's log (see
        crash_hints) goes to the status bar. Off the UI thread: reads the log."""
        from ..crash_hints import crash_hint
        try:
            with closing(db_con()) as con:
                cur = con.execute("SELECT * FROM games WHERE id=?", (gid,))
                row = cur.fetchone()
                game = dict(zip((c[0] for c in cur.description), row)) if row else None
            if not game:
                return
            text = crash_hint(NAGO_HOME / "logs" / f"{slugify(game['name'])}_{gid}.log", game)
            if text:
                _NAGOLog.session(f"[crash-hint] {game['name']}: {text}")
                self.status_warning.emit(f"{game['name']}: {text}")
        except RuntimeError:
            pass        # page gone (app quitting)
        except Exception as e:
            _NAGOLog.session(f"[warn] crash hint for game {gid}: {e}")

    def _log_resolved_proton(self, gid: int) -> None:
        """Thread: log the Proton build umu actually ran, read back from the
        game's log (umu prints it at startup) — the only place it's known for
        the auto choices. Off the UI thread: the log can be large."""
        from ..launch import _find_proton_install_dir, _resolve_proton_from_umu_log
        con = None
        try:
            con = db_con()
            row = con.execute("SELECT name, game_type, proton_path FROM games WHERE id=?",
                              (gid,)).fetchone()
            con.close()
            con = None
            if not row or row[1] not in ("proton", "gog"):
                return
            build, channel = _resolve_proton_from_umu_log(
                NAGO_HOME / "logs" / f"{slugify(row[0])}_{gid}.log")
            if not (build or channel):
                return
            lines = [f"Proton resolved {build or '(unknown build)'}"
                     + (f"  via {channel}" if channel else "")]
            install = _find_proton_install_dir(channel, build)
            if not install:
                # umu reports the display name, which can differ from the
                # folder (CachyOS: 'Proton-CachyOS Latest' in '...-x86_64_v3').
                # A pinned real folder is what ran.
                pp = (row[2] or get_setting("default_proton", self.config) or "").strip()
                if pp and pp not in (UMU_DEFAULT_SENTINEL, "GE-Proton", SYSTEM_WINE_SENTINEL):
                    ppd = Path(pp)
                    if ppd.name == "proton":
                        ppd = ppd.parent
                    if ppd.is_dir():
                        install = str(ppd)
            lines.append(f"Proton dir     {install}" if install
                         else "Proton dir     (umu-managed — not found on disk)")
            for ln in lines:
                _NAGOLog.launch(ln)
        except Exception as e:
            _NAGOLog.session(f"[warn] resolved-Proton read failed for game {gid}: {e}")
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
