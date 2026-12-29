"""Automatic backups and post-exit hook sequencing."""

import json

from PyQt6.QtCore import QTimer

from ..common import _fmt_stamp_short
from ..logs import _NAGOLog
from ..db import db_get_game
from .. import backup_engine as _engine
from ..backup_ui import run_job
from ..saves_ui import ManualBackupWorker
from ..editor_data import update_backup


class ExitBackups:
    # Longest a post-exit command waits for the auto-backup.
    _POST_EXIT_WAIT_MS = 5 * 60 * 1000

    def _auto_backup_game(self, gid: int, on_finished=None, *, launched=None) -> None:
        """
        Run find→backup silently after game exit.
        Shows a pill on the GameCard: "Backing up…" → "Saved ✓" or "Backup failed".
        No dialogs; no blocking the UI.

        on_finished: called once when the backup has ended whichever way
        (every path ends in a final pill), or after _POST_EXIT_WAIT_MS if it
        never does — the exit path chains the post-exit command on it.
        """
        _fired = [False]

        def _finished(why: str = "") -> None:
            if _fired[0] or on_finished is None:
                return
            _fired[0] = True
            if why:
                _NAGOLog.launch(f"Post-exit cmd  {why}")
            try:
                on_finished()
            except Exception as e:
                _NAGOLog.session(f"[warn] after-backup step failed for game {gid}: {e}")

        if on_finished is not None:
            QTimer.singleShot(self._POST_EXIT_WAIT_MS,
                              lambda: _finished("backup still running after 5 min — "
                                                "running it anyway"))
        # Read the game row from DB so we have a fresh copy with all fields.
        try:
            game = db_get_game(gid)
        except Exception as e:
            _NAGOLog.session(f"[auto-backup] DB read failed for game {gid}: {e}")
            _finished()
            return

        if not game:
            _finished()
            return

        # Edits during play apply to the next launch. Back up the prefix
        # that just ran, using the latest backup preferences from the DB.
        if launched and launched.get("game_type") in ("proton", "gog") and launched.get("prefix_path"):
            game = dict(game, game_type=launched["game_type"], prefix_path=launched["prefix_path"])

        def _set_pill(state: str) -> None:
            if state != "running":
                _finished()
            self.backup_changed.emit(gid, state)

        def _cleanup(worker) -> None:
            workers = self._auto_bk_workers.get(gid, [])
            if worker in workers:
                workers.remove(worker)
            if not workers:
                self._auto_bk_workers.pop(gid, None)

        _set_pill("running")
        _NAGOLog.session(f"[auto-backup] starting for game {gid} '{game.get('name','')}'")

        def _run_manual(why: str) -> bool:
            """Raw-copy the stored manual paths. False when none are stored
            (nothing started). No dialog can open mid-exit, so this never
            prompts."""
            raw = (game.get("custom_save_paths") or "").strip()
            paths = []
            if raw:
                try:
                    data = json.loads(raw)
                    if isinstance(data, list):
                        paths = [str(p) for p in data if str(p).strip()]
                except Exception:
                    paths = []
            if not paths:
                return False
            _NAGOLog.session(
                f"[auto-backup] {why} — manual raw copy for game {gid} "
                f"'{game.get('name','')}'"
            )
            mbk = ManualBackupWorker(game, paths, "auto")

            def _on_manual_done(result: dict) -> None:
                import datetime as _dt
                fc = result.get("fileCount", 0)
                if not fc:                  # no save yet, or the saves moved
                    _set_pill("nosaves")
                    _cleanup(mbk)
                    return
                mb = result.get("totalBytes", 0) / (1024 * 1024)
                stamp = result.get("stamp", _fmt_stamp_short(_dt.datetime.now()))
                # Nothing new to save: the backup that has these files stands.
                if not result.get("unchanged"):
                    try:
                        update_backup(gid, last_auto_backup=stamp,
                                      auto_backup_summary=f"{fc} file(s) ({mb:.1f} MB)")
                    except Exception as e:
                        _NAGOLog.session(
                            f"[auto-backup] manual DB write failed for game {gid}: {e}"
                        )
                _set_pill("partial" if result.get("missing") else "success")
                _NAGOLog.session(
                    f"[auto-backup] manual success  game {gid} '{game.get('name','')}'  "
                    f"files={fc}  size={mb:.2f} MB"
                    + ("  unchanged, already backed up" if result.get("unchanged") else "")
                )
                _cleanup(mbk)

            def _on_manual_failed(msg: str) -> None:
                _set_pill("failed")
                _NAGOLog.session(f"[auto-backup] manual failed game {gid}: {msg}")
                _cleanup(mbk)

            mbk.done.connect(_on_manual_done)
            mbk.failed.connect(_on_manual_failed)
            mbk.finished.connect(mbk.deleteLater)
            self._auto_bk_workers.setdefault(gid, []).append(mbk)
            mbk.start_or_fail(_on_manual_failed)
            return True

        # Per-game "Use Ludusavi" off → raw-copy the stored manual paths instead
        # of running ludusavi. If none are stored we fail the pill rather than
        # prompting.
        if not int(game.get("use_ludusavi", 1) or 0):
            if not _run_manual("Use Ludusavi off"):
                _set_pill("failed")
                _NAGOLog.session(
                    f"[auto-backup] Use Ludusavi off but no manual paths for "
                    f"game {gid} '{game.get('name','')}' — skipped"
                )
            return

        # Ludusavi mode backs up only a match the user confirmed (the ✓ on
        # the Save backups tab). An unconfirmed guess could be the wrong game,
        # and nothing can ask mid-exit, so it is skipped with its own pill.
        title = (game.get("ludusavi_title") or "").strip()
        if not title or not int(game.get("ludusavi_confirmed") or 0):
            _set_pill("unconfirmed")
            _NAGOLog.session(
                f"[auto-backup] skipped game {gid} '{game.get('name','')}': "
                f"Ludusavi match not confirmed"
            )
            return
        if not _engine.available():
            _set_pill("failed")
            _NAGOLog.session(f"[auto-backup] skipped game {gid}: ludusavi not found")
            return

        def _on_done(summary: dict) -> None:
            if summary.get("anyFailed"):
                _on_failed("Ludusavi reported incomplete saves")
                return
            n = int(summary.get("fileCount", 0) or 0)
            if n < 1:
                # Ran clean, copied nothing: no save yet, or the saves moved.
                _set_pill("nosaves")
                _NAGOLog.session(
                    f"[auto-backup] '{title}' found no save files for game {gid}"
                )
                return
            import datetime as _dt
            mb = summary.get("totalBytes", 0) / (1024 * 1024)
            if not summary.get("unchanged"):
                try:
                    update_backup(gid, last_auto_backup=_fmt_stamp_short(_dt.datetime.now()),
                                  auto_backup_summary=f"{n} file(s) ({mb:.1f} MB)")
                except Exception as e:
                    _NAGOLog.session(f"[auto-backup] DB write failed for game {gid}: {e}")
            _set_pill("success")
            _NAGOLog.session(
                f"[auto-backup] success  game {gid} '{game.get('name','')}'  "
                f"title='{title}'  files={n}  size={mb:.2f} MB  path='{summary.get('root')}'"
                + ("  unchanged, already backed up" if summary.get("unchanged") else "")
            )

        def _on_failed(msg: str) -> None:
            _set_pill("failed")
            _NAGOLog.session(f"[auto-backup] backup failed game {gid}: {msg}")

        run_job(_engine.backup, game, title, "auto",
                on_done=_on_done, on_failed=_on_failed)
