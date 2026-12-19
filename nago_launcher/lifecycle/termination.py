"""Shared prefix checks, launch cancellation and forced termination."""

import os
import signal
import threading

from ..logs import _NAGOLog
from ..widgets_base import NAGOMessageBox
from ..prefix import PrefixLookupError, _norm_prefix_path, resolve_prefix
from ..proton import proton_directory
from ..processes import _kill_steam_appid_processes, _kill_wineserver_for_prefix
from ..wine_reg import _restore_tool_dpi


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
        """Force-kill a running game and everything it spawned (gamescope,
        umu, Proton, wine, and that prefix's wineserver). Steam games are
        handled separately via _kill_steam_appid_processes() since NAGO
        doesn't own that process — it only hands off a steam:// URL.

        After the kill, _poll_running_games() picks up the dead process on
        its next 2-second tick and runs the usual exit cleanup (playtime,
        post-exit command, auto-backup, card UI, upscaler teardown) — no
        need to duplicate any of that here."""
        gid   = game["id"]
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

        # A forced stop must never create a prefix or redirect the sweep to another folder
        # when a pinned drive is unmounted. Use the same ID-based resolution as deletion.
        pfx = ""
        peers: list[str] = []
        if gtype in ("proton", "gog"):
            try:
                pfx = str(resolve_prefix(game, persist=False))
                peers = self._prefix_peers_running(pfx, gid)
            except PrefixLookupError as exc:
                _NAGOLog.session(f"[warn] skipped prefix sweep: {exc}")

        _peer_warn = ""
        if peers:
            _peer_warn = (
                f"<br><br><b>{', '.join(peers)}</b> "
                f"{'is' if len(peers) == 1 else 'are'} also running in this same "
                f"Wine prefix. NAGO will kill only {gname}'s own processes and "
                f"leave the shared prefix alone, so a wedged process may survive."
            )

        box = NAGOMessageBox(
            "warning",
            "Force Terminate",
            f"Force-terminate <b>{gname}</b>?<br><br>"
            f"This kills the game and everything it spawned immediately — "
            f"any unsaved progress will be lost.{_peer_warn}",
            parent=self.parent(),
            buttons=("Force Terminate", "Cancel"),
            default_button="Cancel",
        )
        box.exec()
        if box.result_label() != "Force Terminate":
            return

        # Kill comet FIRST, before any type-specific branch and before the
        # _running_games guard below. Both of those can return early, and the
        # case where they do is exactly the case where comet is stranded: a
        # game that died without ever connecting never set comet's
        # ever_connected flag, so --quit will not fire and the process would
        # outlive the force-terminate that was supposed to clean it up.
        # Safe no-op for games that never had one.
        self._stop_comet(gid)

        if gtype == "steam":
            appid = (game.get("exe_path") or "").strip()
            if appid:
                killed = _kill_steam_appid_processes(appid)
                _NAGOLog.launch(f"[force-terminate] steam appid={appid}  killed={killed} processes")
                if killed:
                    self.status_message.emit(f"Termination requested for {gname}")
                else:
                    self.status_warning.emit(f"No Steam processes terminated for {gname}")
            return

        entry = self._running_games.get(gid)
        if not entry:
            return
        proc = entry[0]
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                return  # Already gone. Let the exit poll perform cleanup.
            except Exception as exc:
                _NAGOLog.session(f"[warn] force terminate game {gid} failed: {exc}")
                self.status_warning.emit(f"Could not terminate {gname}. See the session log.")
                return

        # Tool DPI restore is claimed here rather than left to the exit poll.
        # The poll would fire it ~0-2s from now, i.e. WHILE the prefix sweep
        # below is still running — and the restore's own `umu-run reg delete`
        # carries WINEPREFIX=<pfx> in its environ, so the sweep would SIGKILL
        # the very process doing the restore and the DPI override would stay
        # applied. Claiming it now and chaining it AFTER the sweep removes the
        # race. Popping also stops the poll from double-firing it.
        _dpi_info = self._tool_dpi_restore.pop(gid, None)

        if gtype in ("proton", "gog") and pfx:
            if peers:
                # Another entry is live in this same prefix (tool sharing a
                # game's prefix). _kill_wineprefix_processes SIGKILLs EVERY
                # process carrying WINEPREFIX=<pfx> with no notion of ownership,
                # so sweeping here would kill the other entry too and lose its
                # unsaved progress. The killpg() above already took down this
                # entry's own process tree; deliberately stop there.
                _NAGOLog.launch(
                    f"[force-terminate] {gname}: prefix sweep SKIPPED — "
                    f"still running in this prefix: {', '.join(peers)}. "
                    f"One wineserver serves the whole prefix, so it can't be "
                    f"killed without taking those down too. If {gname} left a "
                    f"wedged process behind, close {' and '.join(peers)} as well, "
                    f"then force-terminate again for a full prefix cleanup."
                )
                if _dpi_info:
                    threading.Thread(target=_restore_tool_dpi,
                                     args=_dpi_info, daemon=True).start()
            else:
                # Runs on a daemon thread, not inline — this is a Qt slot on the
                # UI thread, and wineserver -k has a 5-second timeout that would
                # otherwise freeze the window while it waits. game_name is baked
                # into the log line (not left bare) because this fires async —
                # if another game launches before this completes, clear_launch()
                # will have wiped the buffer this is writing into, and without
                # attribution the kill-count line would read as belonging to
                # whatever's currently on top.
                def _sweep_then_restore(_p=pfx, _g=gname, _d=_dpi_info):
                    _kill_wineserver_for_prefix(
                        _p, log_fn=lambda msg: _NAGOLog.launch(
                            f"[force-terminate] {_g}: {msg}"))
                    if _d:
                        _restore_tool_dpi(*_d)
                        _NAGOLog.launch(
                            f"[force-terminate] {_g}: tool DPI restored after sweep")
                threading.Thread(target=_sweep_then_restore, daemon=True).start()
        elif _dpi_info:
            threading.Thread(target=_restore_tool_dpi,
                             args=_dpi_info, daemon=True).start()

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
        self.status_message.emit(f"Force-terminated {gname}")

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
