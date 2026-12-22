"""Shared prefix checks, launch cancellation and forced termination."""

import os
import signal
import threading

from ..logs import _NAGOLog
from ..widgets_base import NAGOMessageBox
from ..prefix import _norm_prefix_path, iter_wine_prefixes, resolve_prefix
from ..proton import proton_directory
from ..processes import _kill_steam_appid_processes, _kill_wineserver_for_prefix
from ..programs import is_helper, launcher_kind
from ..wine_reg import _restore_tool_dpi
from .windows import snapshot, stop_verified


class Termination:
    def _running_prefix_rows(self, pfx: str, exclude_gid: int):
        """Yield matching games and tools from both grids, including symlink aliases."""
        try:
            target = _norm_prefix_path(pfx)   # also folds a trailing 'pfx'
        except Exception:
            return
        for controller in (self, self.peer):
            if controller is None:
                continue
            for rgid in controller._running_games:
                if rgid == exclude_gid:
                    continue
                row = controller._entries.get(rgid)
                if row is None:
                    continue
                if (row.get("game_type") or "") not in ("proton", "gog"):
                    continue
                try:
                    rp = _norm_prefix_path(resolve_prefix(row, persist=False))
                except Exception:
                    continue
                if rp == target:
                    yield row

    def _prefix_peers_running(self, pfx: str, exclude_gid: int) -> list[str]:
        rows = self._running_prefix_rows(pfx, exclude_gid)
        return list(dict.fromkeys(row.get("name") or "(unnamed)" for row in rows))

    def _prefix_peer_runner_mismatch(self, pfx: str, exclude_gid: int,
                                     this_runner: str) -> list[str]:
        """Names of running prefix peers whose Proton build differs from
        `this_runner`.

        umu's FAQ allows concurrent launches into one prefix via
        PROTON_VERB=runinprefix, but only when each launch's Proton/wine
        configuration is otherwise equivalent. NAGO lets every row pin its own
        proton_path, so a tool on GE-Proton can share a prefix with a game on
        Proton-CachyOS — a mismatch upstream explicitly warns produces
        "unexpected behavior", and the kind of thing that has left a prefix
        needing repair in this project before.

        Compares the same normalised value the launch path feeds to
        build_umu_env (directory, not the proton script inside it) so a row
        storing '.../GE-Proton/proton' and one storing '.../GE-Proton' don't
        read as different. Never raises; an empty list means 'no mismatch
        detected', which is also the safe answer on error.
        """
        def _norm(val: str) -> str:
            val = (val or "").strip()
            try:
                return proton_directory(val)
            except (OSError, RuntimeError, ValueError):
                return val

        mine = _norm(this_runner)
        return list(dict.fromkeys(
            row.get("name") or "(unnamed)"
            for row in self._running_prefix_rows(pfx, exclude_gid)
            if _norm(row.get("proton_path") or "") != mine))

    def terminate(self, game: dict):
        """Stop this launch only. A single Wine prefix may host unrelated apps."""
        gid   = game["id"]
        game = self._entries.get(gid, game)
        gname = game.get("name", "Game")
        gtype = game.get("game_type", "native")

        # Prep can finish while a confirmation dialog is open. Cancelling
        # this worker must never kill a running game or a later retry.
        worker = self._launch_prep_workers.get(gid)
        if worker is not None:
            box = NAGOMessageBox(
                "warning", "Cancel launch", f"Cancel launching <b>{gname}</b>?",
                parent=self.parent(), buttons=("Cancel launch", "Keep launching"),
                default_button="Keep launching",
            )
            box.exec()
            if (box.result_label() != "Cancel launch"
                    or self._launch_prep_workers.get(gid) is not worker):
                return
            self._launch_prep_workers.pop(gid)
            worker.requestInterruption()
            self._launching_games.discard(gid)
            self._launch_clicked.pop(gid, None)
            self.state_changed.emit(gid, False, False)
            restore = self._release_hdr(gid, "launch cancelled")
            if restore:
                self._run_hdr_restore(restore, "launch cancelled — back to SDR")
            _NAGOLog.session(f"[force-terminate] {gname}: launch cancelled during prep")
            self.status_message.emit(f"Launch cancelled: {gname}")
            return

        entry = self._running_games.get(gid)
        steam = self._steam_watched.get(str(game.get("exe_path", "")).strip())
        windows = gtype in ("proton", "gog")
        session = self._windows.get(gid)
        targets = session.targets if session else ()
        detail = ("If other programs share its Wine prefix, NAGO asks before stopping them "
                  "too." if windows else "This stops the application immediately.")
        box = NAGOMessageBox(
            "warning",
            "Force Terminate",
            f"Force-terminate <b>{gname}</b>?<br><br>"
            f"{detail} Any unsaved progress will be lost.",
            parent=self.parent(),
            buttons=("Force Terminate", "Cancel"),
            default_button="Cancel",
        )
        box.exec()
        if box.result_label() != "Force Terminate":
            return

        # A modal prompt runs a nested Qt loop. Exit, relaunch or a handoff
        # can replace the original session while the user is deciding.
        if gtype != "steam" and (not entry or self._running_games.get(gid) is not entry):
            return
        if gtype == "steam":
            appid = (game.get("exe_path") or "").strip()
            if appid and steam and self._steam_watched.get(appid) is steam:
                killed = _kill_steam_appid_processes(appid)
                _NAGOLog.launch(f"[force-terminate] steam appid={appid}  killed={killed} processes")
                if killed:
                    self.status_message.emit(f"Termination requested for {gname}")
                else:
                    self.status_warning.emit(f"No Steam processes terminated for {gname}")
            return

        proc = entry[0]
        if windows:
            # A missing session (no pre-launch snapshot) or a failed one can't
            # verify anything, but it is not a reason to refuse: the fallback
            # below still stops the launch when the prefix is ours alone.
            if session is not None and (self._windows.get(gid) is not session
                                        or targets != session.targets or session.stop.is_set()):
                self.status_warning.emit("Game processes changed or could not be verified. Try again.")
                return
            if session is not None and proc.poll() is not None and session.awaiting_restart():
                # Nothing of ours is left to stop, only the wait for the launcher.
                session.forced = True
                self.status_message.emit(f"No longer waiting for {gname}")
                return
            verified = session is not None and not session.failed
            if session is not None:
                pfx = session.prefix
            else:
                try:
                    pfx = _norm_prefix_path(resolve_prefix(game, persist=False))
                except Exception as exc:
                    _NAGOLog.session(f"[warn] force terminate {gname}: no prefix: {exc}")
                    self.status_warning.emit(f"Cannot find the Wine prefix of {gname}.")
                    return
            # A Utility may itself be the store client another game depends on.
            # Recheck both grids and externally started programs after the prompt.
            if verified and launcher_kind(session.exe):
                try:
                    _, current = snapshot(session.prefix)
                    others = {pid for pid, path in current if not is_helper(path)} - session.alive()
                    users = self._prefix_peers_running(session.prefix, gid)
                    if others and not users:
                        users = ["other programs"]
                except OSError:
                    users = ["programs NAGO could not check"]
                if users:
                    # Never a dead end: the game sharing this prefix may be the
                    # frozen one, and its own Force Terminate points back here.
                    if not self._confirm_stop_prefix(gname, users, entry, gid):
                        return
                    self._stop_whole_launch(game, proc, pfx)
                    session.forced = True
                    targets = ()
            if verified and targets:
                if not stop_verified(targets, session):
                    self.status_warning.emit("Could not verify or stop the game. Other programs were left alone.")
                    return
            elif session is None or not session.forced:
                # No identified game process: the game quit and left its
                # launcher or a helper open, a cancelled sign-in left only
                # services, the exe was not recognised, or tracking failed.
                # Refusing here left the card on Running for good.
                sharing = self._prefix_sharers(session, pfx, gid)
                if sharing is None:
                    sharing = ["programs NAGO could not check"]
                if not sharing:
                    self._stop_whole_launch(game, proc, pfx)
                elif verified and not session.started and not session.launcher and proc.poll() is None:
                    # Shared prefix and nothing recognisable yet. The runner's
                    # process group can hold the wineserver's helpers that the
                    # other programs need, so only the runner itself goes.
                    try:
                        proc.kill()
                    except OSError:
                        self.status_warning.emit("Could not stop the runner.")
                        return
                else:
                    # Asking the user to close the other program first was a
                    # deadlock when that program is the frozen one (game and
                    # launcher Utility each pointed at the other). Ask instead.
                    if not self._confirm_stop_prefix(gname, sharing, entry, gid):
                        return
                    self._stop_whole_launch(game, proc, pfx)
            if session is not None:
                session.forced = True
        else:
            try:
                if proc.poll() is not None:
                    return
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    return
                except Exception as exc:
                    _NAGOLog.session(f"[warn] force terminate game {gid} failed: {exc}")
                    self.status_warning.emit(f"Could not terminate {gname}. See the session log.")
                    return

        # Upscaler runs as its own separate Popen (no start_new_session), so
        # it's outside the process group killpg() above just targeted. The
        # normal exit path only sends it a polite .terminate() (SIGTERM) —
        # not good enough for a force-kill, since a stuck process (exactly
        # what this feature exists for) can ignore that. Kill it directly.
        _up = self._upscale_procs.pop(gid, None)
        if _up is not None:
            try:
                _up.kill()
                _NAGOLog.launch(f"[force-terminate] upscaler killed  pid={_up.pid}  game_id={gid}")
            except ProcessLookupError:
                pass
            except OSError as exc:
                self._upscale_procs[gid] = _up
                _NAGOLog.session(f"[warn] could not stop upscaler for game {gid}: {exc}")

        _NAGOLog.launch(f"[force-terminate] game_id={gid}  pid={proc.pid}")
        self.status_message.emit(f"Termination requested for {gname}")

    def _prefix_sharers(self, session, pfx: str, gid: int):
        """Names of what else uses this prefix; [] when it is ours alone and
        None when that can't be checked. Without a pre-launch snapshot only
        NAGO's own entries can be seen (the behaviour before verified stops)."""
        names = self._prefix_peers_running(pfx, gid)
        if not names and session is not None and session.existing:
            try:
                _, current = snapshot(pfx)
            except OSError:
                return None
            if session.warm_in(current):
                names.append("a program that was already running")
        return names

    def _confirm_stop_prefix(self, gname: str, users, entry, gid: int) -> bool:
        """Second prompt when stopping this entry means stopping the whole
        prefix. False if declined or if the session changed meanwhile."""
        verb = "use" if len(users) > 1 or users[0].endswith("programs") else "uses"
        box = NAGOMessageBox(
            "warning", "Stop Everything in the Prefix?",
            f"<b>{', '.join(users)}</b> also {verb} this Wine prefix, so NAGO can't stop "
            f"<b>{gname}</b> on its own.<br><br>Stop everything in the prefix? "
            f"Unsaved progress in all of them will be lost.",
            parent=self.parent(), buttons=("Stop Everything", "Cancel"),
            default_button="Cancel")
        box.exec()
        return (box.result_label() == "Stop Everything"
                and self._running_games.get(gid) is entry)

    def _stop_whole_launch(self, game: dict, proc, pfx: str) -> None:
        """Kill the runner's process group, then end the prefix's wineserver
        and every process left in it."""
        gid, gname = game["id"], game.get("name", "Game")
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass   # Already gone. The sweep below still clears the prefix.
        # The runner got WINEPREFIX spelled as stored (symlinks kept), and
        # _exact_prefix_pids matches that literally. pfx is the resolved form.
        try:
            literal = str(resolve_prefix(game, persist=False))
        except Exception:
            literal = pfx
        # Claim the tool DPI restore now and run it after the sweep: the exit
        # poll would fire it during the sweep, which would kill its own
        # `reg delete` (same WINEPREFIX) and leave the override applied.
        dpi = self._tool_dpi_restore.pop(gid, None)

        def sweep():
            log = lambda msg: _NAGOLog.launch(f"[force-terminate] {gname}: {msg}")
            _kill_wineserver_for_prefix(literal, log_fn=log)
            # Entries sharing the prefix may spell it differently (symlink
            # alias, trailing /pfx). Same real folder means same wineserver,
            # so the user's "Stop Everything" covers them too.
            try:
                rest = [int(d.name) for d, key in iter_wine_prefixes(skip_pid=str(os.getpid()))
                        if key == pfx]
            except OSError:
                rest = []
            for pid in rest:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            if rest:
                log(f"{len(rest)} more process(es) under other spellings of the prefix killed")
            if dpi:
                _restore_tool_dpi(*dpi)
                log("tool DPI restored after sweep")

        # wineserver -k can take 5 s. Never block the UI thread on it.
        threading.Thread(target=sweep, name="nago-force-sweep", daemon=True).start()
        _NAGOLog.launch(f"[force-terminate] {gname}: no game process identified and nothing "
                        f"else uses the prefix, ending the whole launch")

    def _discard_cancelled_prep(self, prep: dict) -> None:
        """Late result of a prep worker whose launch was cancelled with Force
        Terminate: stop the comet it started and put the display back if it
        switched HDR and no other HDR game holds the monitor."""
        try:
            _cp = (prep or {}).get("comet_proc")
            if _cp is not None:
                _cp.terminate()
        except ProcessLookupError:
            pass
        except OSError as exc:
            _NAGOLog.session(f"[warn] cancelled launch Comet cleanup failed: {exc}")
        try:
            if ((prep or {}).get("hdr_will_fire") and prep.get("hdr_post_cmd")
                    and not self._hdr_games):
                self._run_hdr_restore(prep["hdr_post_cmd"],
                                      "cancelled launch — back to SDR")
        except Exception as e:
            _NAGOLog.session(f"[warn] cancelled-prep cleanup failed: {e}")
